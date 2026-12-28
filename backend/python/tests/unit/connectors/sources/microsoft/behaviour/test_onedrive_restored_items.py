"""A file restored from the OneDrive recycle bin comes back from ours.

The connector, the Graph SDK and the entities processor are real. Microsoft's HTTP is the stub the sync tests use, and
our store keeps what a sync deletes in the trash (``tests/support/trash_store.py``).
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from ms_graph_fakes import FakeConfigService, graph_error, page, route_microsoft_http
from test_onedrive_sync_behaviour import (
    CONNECTOR_ID,
    DRIVE,
    FOLDER_UNIQUE_ID,
    INHERITING_UNIQUE_ID,
    LIST_REST,
    MODULE,
    Tenant,
    certificate_config,
    deleted_business_item,
    delta_link,
    drive_item,
    guid_etag,
    onedrive_config,
    serve_unique_items,
    sharepoint_rest,  # noqa: F401 - the fixture, used by name
    user_grant,
)

from app.connectors.sources.microsoft.onedrive.connector import OneDriveConnector
from tests.support.harness_edition import default_harness_edition  # noqa: F401 - the fixture, used by name
from tests.support.trash_store import LIVE, TRASH, RestoredItemContract, TrashWorld

if TYPE_CHECKING:
    from ms_graph_fakes import MicrosoftCloudStub

pytestmark = pytest.mark.usefixtures("default_harness_edition")

ANA, BEN, CAL = "ana@acme.com", "ben@acme.com", "cal@acme.com"
OWNER = user_grant("u-ana", ANA, "owner")


class _OneDrive:
    """Ana's OneDrive: folder d1 with the file f1 in it. Its delta reports a changed item once, as it is now."""

    item = "f1"
    version_step = 0

    def __init__(self, cloud: MicrosoftCloudStub, config: dict[str, Any]) -> None:
        self.cloud = cloud
        self.trash = TrashWorld(CONNECTOR_ID)
        self.tenant = Tenant(cloud, SimpleNamespace(add_active_user=self.trash.add_user))
        self.feed = self.tenant.add_user("u-ana", ANA, "Ana")
        self.config = FakeConfigService(CONNECTOR_ID, config)
        self.connector: OneDriveConnector | None = None
        self.link = 0
        self.report(self.folder(), self.file())
        self.tenant.share("d1", [OWNER, user_grant("u-ben", BEN)])
        self.tenant.share("f1", [OWNER, user_grant("u-ben", BEN)])
        self.tenant.download_url("f1")
        for email in (BEN, CAL):
            self.trash.add_user(email)

    @staticmethod
    def folder() -> dict[str, Any]:
        return drive_item("d1", "Plans", folder=True, etag=guid_etag(FOLDER_UNIQUE_ID))

    @staticmethod
    def file() -> dict[str, Any]:
        return drive_item("f1", "plan.pdf", parent="d1", etag=guid_etag(INHERITING_UNIQUE_ID))

    def report(self, *items: dict[str, Any]) -> None:
        self.feed.by_token[f"D{self.link}" if self.link else None] = page(
            list(items), delta_link=delta_link("u-ana", f"D{self.link + 1}")
        )
        self.link += 1

    async def sync(self) -> None:
        if self.connector is None:
            self.connector = OneDriveConnector(
                logging.getLogger("test.onedrive"), self.trash.processor, self.trash.provider, self.config,
                CONNECTOR_ID, "team", "creator-1",
            )
            assert await self.connector.init() is True
        await self.connector.run_sync()

    def delete(self) -> None:
        self.report(deleted_business_item("f1"))

    def restore(self) -> None:
        self.report(self.file())


@pytest.fixture
def routed(cloud: MicrosoftCloudStub, monkeypatch: pytest.MonkeyPatch) -> MicrosoftCloudStub:
    route_microsoft_http(monkeypatch, cloud, MODULE)
    return cloud


@pytest.fixture
def source(routed: MicrosoftCloudStub) -> _OneDrive:
    return _OneDrive(routed, onedrive_config())


class TestOneDrive(RestoredItemContract):
    async def test_a_reader_removed_at_the_source_while_it_was_in_the_trash_stays_removed(self, source: _OneDrive) -> None:
        await self.deleted_at_the_source(source)
        assert source.trash.readers("f1") == {ANA, BEN}

        source.tenant.share("f1", [OWNER, user_grant("u-cal", CAL)])
        source.restore()
        await source.sync()

        assert source.trash.where("f1") == LIVE
        assert source.trash.readers("f1") == {ANA, CAL}

    async def test_a_file_whose_sharing_cannot_be_read_comes_back_to_nobody_until_it_can(self, source: _OneDrive) -> None:
        await self.deleted_at_the_source(source)
        assert source.trash.readers("f1") == {ANA, BEN}

        source.tenant.share("f1", graph_error(403, "accessDenied"))
        source.restore()
        await source.sync()
        assert source.trash.where("f1") == LIVE
        assert source.trash.readers("f1") == set()

        source.tenant.share("f1", [OWNER])
        await source.sync()
        assert source.trash.readers("f1") == {ANA}

    async def test_a_file_whose_sharing_is_unavailable_for_now_waits_for_it(self, source: _OneDrive) -> None:
        """The change is read again by the next sync, as a new file's is, so it is never stored with a guess."""
        await self.deleted_at_the_source(source)

        source.tenant.share("f1", graph_error(503, "serviceNotAvailable"))
        source.restore()
        await source.sync()
        assert source.trash.where("f1") == TRASH

        source.tenant.share("f1", [OWNER, user_grant("u-ben", BEN)])
        await source.sync()      # OneDrive has nothing new to report: the same page again
        assert source.trash.where("f1") == LIVE
        assert source.trash.readers("f1") == {ANA, BEN}

    async def test_a_file_a_filter_now_leaves_out_stays(self, source: _OneDrive) -> None:
        await self.deleted_at_the_source(source)
        source.config.config["filters"]["sync"]["values"] = {
            "file_extensions": {"operator": "not_in", "type": "multiselect", "value": ["pdf"]},
        }

        source.restore()
        await source.sync()

        assert source.trash.where("f1") == TRASH
        assert source.trash.events == []

    async def test_a_file_that_inherits_takes_its_folders_access_again(
        self, routed: MicrosoftCloudStub, sharepoint_rest: object,  # noqa: F811
    ) -> None:
        source = _OneDrive(routed, certificate_config())
        serve_unique_items(routed, FOLDER_UNIQUE_ID, inheriting=(INHERITING_UNIQUE_ID,))
        await self.deleted_at_the_source(source)
        source.trash.grant("f1", self.REVOKED)

        source.restore()
        await source.sync()

        assert source.trash.where("f1") == LIVE
        assert source.trash.readers("f1") == set()
        assert source.trash.inherits_from("f1") == {"d1"}

    async def test_a_file_nobody_could_read_the_access_of_does_not_inherit_what_it_did_before(
        self, routed: MicrosoftCloudStub, sharepoint_rest: object,  # noqa: F811
    ) -> None:
        source = _OneDrive(routed, certificate_config())
        serve_unique_items(routed, FOLDER_UNIQUE_ID, inheriting=(INHERITING_UNIQUE_ID,))
        await self.deleted_at_the_source(source)
        assert source.trash.inherits_from("f1") == {"d1"}

        routed.on("GET", LIST_REST, graph_error(503, "serviceNotAvailable"))
        source.tenant.share("f1", graph_error(403, "accessDenied"))
        source.restore()
        await source.sync()

        assert source.trash.where("f1") == LIVE
        assert source.trash.readers("f1") == set()
        assert source.trash.inherits_from("f1") == set()
        assert not routed.calls("GET", f"/v1.0/drives/{DRIVE}/items/f1/children")
