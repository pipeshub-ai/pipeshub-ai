"""A file restored from Nextcloud's trash comes back from ours.

The connector, its HTTP client and the entities processor are real. The server is the fake the sync tests use, and our
store keeps what a sync deletes in the trash (``tests/support/trash_store.py``).
"""

from __future__ import annotations

import asyncio
import logging
import socket
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from nextcloud_behaviour_fakes import FakeConfigService, FakeNextcloud
from test_nextcloud_sync_behaviour import CONNECTOR_ID, CREATOR_EMAIL, auth_config

from app.config.constants.arangodb import DeleteSource
from app.connectors.sources.nextcloud.connector import (
    MAX_HELD_ATTEMPTS,
    NextcloudChangesHeldError,
    NextcloudConnector,
)
from tests.support.trash_store import LIVE, TRASH, RestoredItemContract, TrashWorld

if TYPE_CHECKING:
    from nextcloud_behaviour_fakes import Node


@pytest.fixture(autouse=True)
def no_pause_between_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep

    async def _sleep(_delay: float, *_: object, **__: object) -> None:
        await real_sleep(0)

    monkeypatch.setattr("app.connectors.sources.nextcloud.connector.asyncio.sleep", _sleep)


class _Drive:
    """Alice's Nextcloud with the file plan.txt in the folder docs. The first sync reads it all, later ones its activity."""

    version_step = 0

    def __init__(self, server: FakeNextcloud) -> None:
        self.server = server
        self.trash = TrashWorld(CONNECTOR_ID)
        self.creator = self.trash.add_user(CREATOR_EMAIL)
        self.folder = server.add_folder("docs")
        self.file = server.add_file("docs/plan.txt")
        self.item = self.file.file_id
        self.config = auth_config(server)
        self.connector: NextcloudConnector | None = None

    async def sync(self) -> None:
        if self.connector is None:
            self.connector = NextcloudConnector(
                logging.getLogger("test.nextcloud"), self.trash.processor, self.trash.provider,
                FakeConfigService(CONNECTOR_ID, self.config), CONNECTOR_ID, "personal", self.creator,
            )
            assert await self.connector.init() is True
        await self.connector.run_sync()
        assert not self.server.unrouted, self.server.unrouted

    def delete(self) -> None:
        self.server.delete("docs/plan.txt")

    def restore(self) -> None:
        self.server.restore(self.file)

    def where(self, *nodes: Node) -> list[str | None]:
        return [self.trash.where(node.file_id) for node in nodes]


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> _Drive:
    server = FakeNextcloud()
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", server.network())
    monkeypatch.setattr(socket, "getaddrinfo", server.getaddrinfo)
    return _Drive(server)


class TestNextcloud(RestoredItemContract):
    async def test_a_restored_folder_comes_back_with_what_it_holds(self, source: _Drive) -> None:
        await source.sync()
        source.server.delete("docs")
        await source.sync()
        assert source.where(source.folder, source.file) == [TRASH, TRASH]

        source.server.restore(source.folder)      # one activity, for the folder alone
        await source.sync()

        assert source.where(source.folder, source.file) == [LIVE, LIVE]
        assert source.trash.inherits_from(source.item) == {source.folder.file_id}

    async def test_a_file_restored_outside_its_deleted_folder_comes_back_where_it_is(self, source: _Drive) -> None:
        """Nextcloud restores a file to the top of the drive when its folder is gone too."""
        await self.deleted_at_the_source(source)
        source.server.delete("docs")
        await source.sync()

        source.file.path = "plan.txt"
        source.restore()
        await source.sync()

        assert source.where(source.folder, source.file) == [TRASH, LIVE]
        assert source.trash.row(source.item).get("externalParentId") is None
        assert source.trash.inherits_from(source.item) == {source.server.user}

    async def test_a_folder_shared_again_comes_back_with_what_it_holds(self, source: _Drive) -> None:
        server = source.server
        team = server.share_in("Team", {"brief.txt": b"brief"})
        brief = server.nodes["Team/brief.txt"]
        await source.sync()
        server.unshare("Team")
        await source.sync()
        assert source.where(team, brief) == [TRASH, TRASH]

        server.nodes.update({team.path: team, brief.path: brief})
        server._log("shared", "shared_with_by", {team.file_id: "/Team"}, app="files_sharing")
        await source.sync()

        assert source.where(team, brief) == [LIVE, LIVE]

    @pytest.mark.parametrize("attempts", [1, MAX_HELD_ATTEMPTS], ids=["held", "parked"])
    async def test_what_a_folder_shared_again_holds_comes_back_after_its_listing_failed(self, source: _Drive, attempts: int) -> None:
        server = source.server
        team = server.share_in("Team", {"brief.txt": b"brief"})
        brief = server.nodes["Team/brief.txt"]
        await source.sync()
        server.unshare("Team")
        await source.sync()
        server.nodes.update({team.path: team, brief.path: brief})
        server._log("shared", "shared_with_by", {team.file_id: "/Team"}, app="files_sharing")
        # Nextcloud answers for the folder, and stops once it is saved: only what it holds cannot be read.
        outage = server.outage(
            "PROPFIND", lambda p: p.rstrip("/").endswith("/Team") and source.trash.where(team.file_id) == LIVE,
            lambda: httpx.Response(503),
        )
        for attempt in range(attempts):
            if attempt < MAX_HELD_ATTEMPTS - 1:
                with pytest.raises(NextcloudChangesHeldError):
                    await source.sync()
            else:
                await source.sync()
        assert source.where(team, brief) == [LIVE, TRASH]

        outage.end()
        await source.sync()

        assert source.where(team, brief) == [LIVE, LIVE]

    async def test_a_folder_left_in_the_trash_comes_back_before_a_file_is_saved_in_it(self, source: _Drive) -> None:
        await source.sync()
        source.trash.row(source.folder.file_id).update(
            isDeleted=True, deleteSource=DeleteSource.CONNECTOR.value, deleteBatchId="an-earlier-sync",
        )
        assert source.where(source.folder) == [TRASH]

        source.server.change("docs/plan.txt")
        await source.sync()

        assert source.where(source.folder, source.file) == [LIVE, LIVE]

    async def test_a_file_a_filter_now_leaves_out_stays(self, source: _Drive) -> None:
        await self.deleted_at_the_source(source)
        values: dict[str, Any] = {"file_extensions": {"operator": "not_in", "type": "multiselect", "value": ["txt"]}}
        source.config["filters"] = {"sync": {"values": values}}

        source.restore()
        await source.sync()

        assert source.trash.where(source.item) == TRASH
        assert source.trash.events == []
