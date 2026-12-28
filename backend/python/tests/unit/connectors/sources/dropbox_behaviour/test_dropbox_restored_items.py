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
        self.lookup_error = NOT_FOUND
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
        dropbox.files_get_metadata.side_effect = lambda *_, **__: (
            _ok(self.file()) if self.exists else DropboxResponse(success=False, error=self.lookup_error)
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

    @pytest.mark.parametrize("rev", ["0123456789", "9876543210"], ids=["same revision", "new revision"])
    async def test_an_entry_older_than_the_delete_does_not_bring_it_back(self, source: _Dropbox, rev: str) -> None:
        await self.deleted_at_the_source(source)

        source.changes.append([source.file(rev)])      # listed again, while Dropbox does not find its id
        await self.stays_and_is_asked_about_once(source)

    async def test_an_id_that_now_answers_with_another_item_does_not_bring_it_back(self, source: _Dropbox) -> None:
        await self.deleted_at_the_source(source)

        source.changes.append([source.file()])
        other = source.file()
        other.id = "id:other"
        source.connector.data_source.files_get_metadata.side_effect = lambda *_, **__: _ok(other)
        await self.stays_and_is_asked_about_once(source)

    @staticmethod
    async def stays_and_is_asked_about_once(source: _Dropbox) -> None:
        lookups = source.connector.data_source.files_get_metadata
        lookups.reset_mock()
        await source.sync()
        assert source.trash.where(source.item) == TRASH
        assert source.trash.events == []
        assert lookups.await_count == 1

        await source.sync()      # a clear answer: the cursor has moved on
        assert lookups.await_count == 1
        assert source.trash.where(source.item) == TRASH

    @pytest.mark.parametrize("answered", [False, True], ids=["still no answer", "answered"])
    async def test_a_file_listed_twice_in_one_run_is_noted_once_until_dropbox_answers(
        self, source: _Dropbox, answered: bool,
    ) -> None:
        """Dropbox resets the cursor after the page that lists the file, so the folder is listed from the start."""
        await self.deleted_at_the_source(source)
        source.changes.append([source.file()])
        unclear = DropboxResponse(success=False, error="RateLimitError('r', None, 10)")
        dropbox, health = source.connector.data_source, source.connector._health
        listed_on = dropbox.files_list_folder_continue.side_effect
        dropbox.files_list_folder_continue.side_effect = [
            _ok(SimpleNamespace(entries=[source.file()], cursor="more", has_more=True)),
            DropboxResponse(success=False, error="ApiError('r', ListFolderContinueError('reset', None))"),
        ]
        # A listing from the start shows the file as it is now, not the delete before it.
        dropbox.files_list_folder.side_effect = lambda **_: _ok(
            SimpleNamespace(entries=[source.file()], cursor=str(len(source.changes)), has_more=False)
        )
        dropbox.files_get_metadata.reset_mock()
        dropbox.files_get_metadata.side_effect = [unclear, _ok(source.file()) if answered else unclear]
        await source.sync()

        assert [call.args for call in dropbox.files_get_metadata.await_args_list] == [("id:plan",)] * 2, "once per listing"
        assert health.problems == []
        if answered:
            assert source.trash.where(source.item) == LIVE
            assert health.complete
            return
        assert source.trash.where(source.item) == TRASH
        assert health.unchecked == {"id:plan": "rate_limited"}

        dropbox.files_list_folder_continue.side_effect = listed_on
        dropbox.files_get_metadata.side_effect = lambda *_, **__: _ok(source.file())
        await source.sync()      # the cursor waited
        assert source.trash.where(source.item) == LIVE
        assert health.complete

    async def test_each_listing_of_the_file_waits_for_an_answer(self, source: _Dropbox) -> None:
        """Two members list it in one run, both without a clear answer: neither cursor passes it."""
        shared, ben = "7777", "dbmid:ben"

        async def sync(*members: tuple[str, str]) -> None:
            for member, email in members:
                await source.connector._sync_namespace(member, email, shared, frozenset())

        await sync((MEMBER, ANN), (ben, BEN))
        source.delete()
        await sync((MEMBER, ANN), (ben, BEN))
        assert source.trash.where(source.item) == TRASH

        source.changes.append([source.file()])
        source.lookup_error = "RateLimitError('r', None, 10)"
        await sync((MEMBER, ANN), (ben, BEN))
        source.exists = True
        await sync((ben, BEN))
        assert source.trash.where(source.item) == LIVE

    async def test_a_folder_shared_again_is_listed_from_the_start_until_dropbox_has_answered(self, source: _Dropbox) -> None:
        """Its old cursor would list only what changed since."""
        shared = "7777"

        async def sync() -> None:
            await source.connector._sync_namespace(MEMBER, ANN, shared, frozenset())

        await sync()
        source.delete()
        await sync()
        assert source.trash.where(source.item) == TRASH

        source.changes = [[source.file()], []]
        source.connector._fresh_folders = {shared}
        source.lookup_error = "RateLimitError('r', None, 10)"
        await sync()
        assert source.trash.where(source.item) == TRASH

        source.connector._fresh_folders = set()      # its group is stored again
        source.exists = True
        await sync()
        assert source.trash.where(source.item) == LIVE

    async def test_what_a_listing_from_the_start_no_longer_shows_goes_also_when_the_listing_was_repeated(
        self, source: _Dropbox,
    ) -> None:
        """Dropbox reported the other file's delete only to the cursor that was dropped. The file it cannot answer for
        holds the cursor, not that check, and comes back once Dropbox answers."""
        shared, lookups = "7777", source.connector.data_source.files_get_metadata
        other = source.file()
        other.id, other.name, other.path_lower, other.path_display = "id:other", "other.txt", "/other.txt", "/other.txt"
        source.changes = [[source.file(), other]]

        async def sync() -> None:
            await source.connector._sync_namespace(MEMBER, ANN, shared, frozenset())

        await sync()
        source.delete()
        lookups.side_effect = lambda path, **_: (
            _ok(other) if path == "id:other" else DropboxResponse(success=False, error=NOT_FOUND)
        )
        await sync()
        assert source.trash.where(source.item) == TRASH
        assert source.trash.where("id:other") == LIVE

        # A listing from the start that fails at once.
        source.connector._fresh_folders = {shared}
        source.connector.data_source.files_list_folder.side_effect = lambda **_: (
            DropboxResponse(success=False, error="InternalServerError('r', 503, 'x')")
        )
        await sync()
        assert source.trash.where("id:other") == LIVE

        # The next run repeats it: plan.txt is there again without a clear answer, other.txt is gone.
        source.connector._fresh_folders = set()
        source.changes = [[source.file()], [], []]
        source.connector.data_source.files_list_folder.side_effect = lambda **_: source._since(0)
        lookups.side_effect = lambda path, **_: DropboxResponse(
            success=False, error=NOT_FOUND if path == "id:other" else "RateLimitError('r', None, 10)",
        )
        await sync()
        assert source.trash.where("id:other") == TRASH
        assert source.trash.where(source.item) == TRASH

        lookups.side_effect = lambda path, **_: (
            _ok(source.file()) if path == "id:plan" else DropboxResponse(success=False, error=NOT_FOUND)
        )
        await sync()
        assert source.trash.where(source.item) == LIVE
        assert source.trash.where("id:other") == TRASH

    async def test_the_next_member_who_lists_a_shared_folder_brings_it_back(self, source: _Dropbox) -> None:
        """The first lost the folder between the listing and the question, so Dropbox did not find the id for them."""
        shared, ben = "7777", "dbmid:ben"
        await source.connector._sync_namespace(MEMBER, ANN, shared, frozenset())
        source.delete()
        await source.connector._sync_namespace(MEMBER, ANN, shared, frozenset())
        assert source.trash.where(source.item) == TRASH

        source.changes.append([source.file()])
        source.connector.data_source.files_get_metadata.side_effect = lambda *_, team_member_id=None, **__: (
            _ok(source.file()) if team_member_id == ben else DropboxResponse(success=False, error=NOT_FOUND)
        )
        await source.connector._sync_namespace(MEMBER, ANN, shared, frozenset())
        assert source.trash.where(source.item) == TRASH

        await source.connector._sync_namespace(ben, BEN, shared, frozenset())
        assert source.trash.where(source.item) == LIVE

    @pytest.mark.parametrize(("error", "done"), [(NOT_FOUND, True), ("RateLimitError('r', None, 10)", False)],
                             ids=["not found there", "no answer"])
    async def test_after_a_sharing_change_in_the_trash_a_restore_reads_the_members_again(
        self, source: _Dropbox, error: str, done: bool,
    ) -> None:
        """The change names the file's new place, and the second question asks in the stored one."""
        await self.deleted_at_the_source(source)
        source.readers = (ANN,)
        source.connector.data_source.files_get_metadata.side_effect = lambda *_, team_folder_id=None, **__: (
            _ok(source.file()) if team_folder_id else DropboxResponse(success=False, error=error)
        )
        applied = await source.connector._resync_record_by_external_id("id:plan", MEMBER, ANN, ns_id="7777")
        assert applied is done
        assert source.trash.where(source.item) == TRASH

        source.connector.data_source.files_get_metadata.side_effect = lambda *_, **__: _ok(source.file())
        source.restore()
        await source.sync()
        assert source.trash.where(source.item) == LIVE
        assert source.trash.readers(source.item) == {ANN}

    async def test_it_waits_while_dropbox_cannot_say_whether_it_exists(self, source: _Dropbox) -> None:
        await self.deleted_at_the_source(source)

        source.changes.append([source.file()])
        source.lookup_error = "RateLimitError('r', None, 10)"
        await source.sync()
        assert source.trash.where(source.item) == TRASH

        source.exists = True
        await source.sync()      # the cursor waited for the answer
        assert source.trash.where(source.item) == LIVE

    async def test_a_file_moved_out_of_a_shared_folder_comes_back_where_it_is_listed(self, source: _Dropbox) -> None:
        """The shared folder reports it gone before the member's own folder lists it. An id is found only in the
        namespace the file is in."""
        dropbox, shared = source.connector.data_source, "7777"
        place, listings = shared, {shared: [[source.file()]], None: []}

        def listed(cursor: str = "0", *, team_folder_id: str | None = None, **_: object) -> DropboxResponse:
            changes = listings[team_folder_id]
            entries = [entry for change in changes[int(cursor):] for entry in change]
            return _ok(SimpleNamespace(entries=entries, cursor=str(len(changes)), has_more=False))

        def found(*_: object, team_folder_id: str | None = None, **__: object) -> DropboxResponse:
            return _ok(source.file()) if team_folder_id == place else DropboxResponse(success=False, error=NOT_FOUND)

        dropbox.files_list_folder.side_effect = lambda **kwargs: listed(team_folder_id=kwargs["team_folder_id"])
        dropbox.files_list_folder_continue.side_effect = listed
        dropbox.files_get_metadata.side_effect = found

        async def sync() -> None:
            for folder in (shared, None):
                await source.connector._sync_namespace(MEMBER, ANN, folder, frozenset())

        await sync()
        assert source.trash.where(source.item) == LIVE

        place = None
        listings[shared].append([DeletedMetadata(name="plan.txt", path_lower="/plan.txt", path_display="/plan.txt")])
        listings[None].append([source.file()])
        await sync()

        assert source.trash.where(source.item) == LIVE
        assert source.trash.row(source.item)["externalGroupId"] == MEMBER

    async def test_a_file_a_filter_now_leaves_out_stays(self, source: _Dropbox) -> None:
        await self.deleted_at_the_source(source)
        source.connector.sync_filters = FilterCollection.from_dict(
            {"file_extensions": {"operator": "not_in", "type": "multiselect", "value": ["txt"]}}
        )

        source.restore()
        await source.sync()

        assert source.trash.where(source.item) == TRASH
        assert source.trash.events == []
