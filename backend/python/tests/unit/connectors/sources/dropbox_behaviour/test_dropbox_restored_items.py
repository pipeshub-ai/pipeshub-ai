"""A file restored in Dropbox comes back from our trash, in the connector for a team.

The connector's listing of a member's folder and the entities processor are real. Dropbox's listing is a stand-in that
reports each change once, and our store keeps what a sync deletes in the trash (``tests/support/trash_store.py``).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from dropbox.files import DeletedMetadata, FileMetadata

from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.ee.permission_sync.dropbox_access import DropboxGrants
from app.models.permission import EntityType, Permission, PermissionType
from app.sources.client.dropbox.dropbox_ import DropboxResponse
from tests.support.trash_store import LIVE, TRASH, RestoredItemContract, TrashWorld

if TYPE_CHECKING:
    from collections.abc import Sequence

ANN, BEN = "ann@example.com", "ben@example.com"
MEMBER = "dbmid:ann"
WHEN = datetime(2026, 1, 1, tzinfo=timezone.utc)
NOT_FOUND = "ApiError('r', GetMetadataError('path', LookupError('not_found', None)))"


def _ok(data: object) -> DropboxResponse:
    return DropboxResponse(success=True, data=data)


class _Dropbox:
    """Ann's folder with plan.txt, on which she and Ben are members. ``readers`` None: its members can't be read."""

    item = "id:plan"
    version_step = 0

    def __init__(self) -> None:
        self.trash = TrashWorld("dbx-1")
        for email in (ANN, BEN):
            self.trash.add_user(email)
        self.readers: Sequence[str] | None = (ANN, BEN)
        self.changes: list[list[object]] = [[self.file()]]
        self.exists = True
        with patch("app.connectors.sources.dropbox.connector.DropboxApp"):
            self.connector = DropboxConnector(
                logging.getLogger("test.dropbox"), self.trash.processor, self.trash.provider, AsyncMock(), "dbx-1", "team",
                "admin",
            )
        self.connector.sync_filters = self.connector.indexing_filters = FilterCollection()
        self.connector._convert_dropbox_permissions_to_permissions = self._members
        dropbox = self.connector.data_source = AsyncMock()
        dropbox.files_list_folder.side_effect = lambda **_: self._since(0)
        dropbox.files_list_folder_continue.side_effect = lambda cursor, **_: self._since(int(cursor))
        dropbox.files_get_metadata.side_effect = lambda **_: (
            _ok(self.file()) if self.exists else DropboxResponse(success=False, error=NOT_FOUND)
        )
        dropbox.sharing_create_shared_link_with_settings.return_value = _ok(SimpleNamespace(url="https://dropbox.test/plan"))

    @staticmethod
    def file(rev: str = "0123456789") -> FileMetadata:
        entry = FileMetadata(name="plan.txt", id="id:plan", path_lower="/plan.txt", path_display="/plan.txt", rev=rev,
                             client_modified=WHEN, server_modified=WHEN, size=3)
        entry.has_explicit_shared_members = True
        return entry

    def _since(self, read: int) -> DropboxResponse:
        entries = [entry for change in self.changes[read:] for entry in change]
        return _ok(SimpleNamespace(entries=entries, cursor=str(len(self.changes)), has_more=False))

    async def _members(self, **_: object) -> DropboxGrants | None:
        return None if self.readers is None else DropboxGrants(
            [Permission(email=e, type=PermissionType.READ, entity_type=EntityType.USER) for e in self.readers],
            covered_emails=set(self.readers),
        )

    async def sync(self) -> None:
        await self.connector._sync_namespace(MEMBER, ANN, None, frozenset())

    def delete(self) -> None:
        self.exists = False
        self.changes.append([DeletedMetadata(name="plan.txt", path_lower="/plan.txt", path_display="/plan.txt")])

    def restore(self, rev: str = "0123456789") -> None:
        self.exists = True
        self.changes.append([self.file(rev)])


@pytest.fixture
def source() -> _Dropbox:
    return _Dropbox()


class TestDropboxForATeam(RestoredItemContract):
    async def test_restored_as_a_new_revision_whose_members_cannot_be_read_it_comes_back_to_nobody_until_they_can(
        self, source: _Dropbox,
    ) -> None:
        """Dropbox gives a restored file a new revision. A live file keeps its members while they can't be read."""
        await self.deleted_at_the_source(source)
        assert source.trash.readers(source.item) == {ANN, BEN}

        source.readers = None
        source.restore(rev="9876543210")
        await source.sync()
        assert source.trash.where(source.item) == LIVE
        assert source.trash.readers(source.item) == set()

        source.readers = (ANN,)
        await source.sync()      # the cursor waited for them
        assert source.trash.readers(source.item) == {ANN}

    async def test_a_file_a_filter_now_leaves_out_stays(self, source: _Dropbox) -> None:
        await self.deleted_at_the_source(source)
        source.connector.sync_filters = FilterCollection.from_dict(
            {"file_extensions": {"operator": "not_in", "type": "multiselect", "value": ["txt"]}}
        )

        source.restore()
        await source.sync()

        assert source.trash.where(source.item) == TRASH
        assert source.trash.events == []
