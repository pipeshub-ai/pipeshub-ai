"""Dropbox Team sharing events re-read the changed item, whoever made the change.

Found in a live run of PR #3880: every sharing event made through an app has an
app actor, and reading ``actor.get_user()`` raised, so the event was dropped and
a removed member kept access until a full sync (DB-02, DB-10). The item is now
re-read as the member whose content it is; a shared folder's record group is re-read.
"""

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dropbox.files import FileMetadata

from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.connectors.sources.dropbox.owed import OWED_FILE_READS_KEY
from app.connectors.sources.dropbox.sync_health import SyncHealth
from app.ee.permission_sync.dropbox_team import SHARING_CHANGE_EVENTS
from app.sources.client.dropbox.dropbox_ import DropboxResponse

OWNER = ("dbmid:owner", "owner@acme.com")


def _member_info(member: tuple[str, str]) -> MagicMock:
    return MagicMock(team_member_id=member[0], email=member[1])


def _event(*, context: tuple[str, str] | None, actor: str = "app", actor_member: tuple[str, str] | None = None,
           event_type: str = "shared_content_remove_member", asset: MagicMock | None = None) -> MagicMock:
    event = MagicMock()
    event.event_type._tag = event_type
    event.context = MagicMock()
    event.context.is_team_member.return_value = context is not None
    event.context.get_team_member.return_value = _member_info(context) if context else None
    event.actor.is_user.return_value = actor == "user"
    event.actor.is_admin.return_value = actor == "admin"
    event.actor.get_user.side_effect = (lambda: _member_info(actor_member)) if actor == "user" else AttributeError("tag 'user' not set")
    event.actor.get_admin.side_effect = (lambda: _member_info(actor_member)) if actor == "admin" else AttributeError("tag 'admin' not set")
    event.assets = [asset] if asset else []
    return event


def _file_asset(file_id: str = "id:single") -> MagicMock:
    asset = MagicMock()
    asset.is_file.return_value = True
    asset.is_folder.return_value = False
    asset.get_file.return_value = MagicMock(file_id=file_id, path=MagicMock(namespace_relative=MagicMock(ns_id="ns-home")))
    return asset


@pytest.fixture
def connector() -> DropboxConnector:
    with patch("app.connectors.sources.dropbox.connector.DropboxApp"):
        conn = DropboxConnector(
            logger=logging.getLogger("dropbox-sharing-events"),
            data_entities_processor=MagicMock(),
            data_store_provider=MagicMock(),
            config_service=AsyncMock(),
            connector_id="dbx-conn-1",
            scope="team",
            created_by="admin",
        )
    conn.sync_filters = FilterCollection()
    conn.indexing_filters = FilterCollection()
    conn.data_source = AsyncMock()
    conn.dropbox_cursor_sync_point = MagicMock()
    conn.dropbox_cursor_sync_point.read_sync_point = AsyncMock(return_value={"cursor": "c1"})
    conn.dropbox_cursor_sync_point.update_sync_point = AsyncMock()
    conn.data_entities_processor.skips_permission_writes = AsyncMock(return_value=False)
    return conn


class TestSharingEventMember:
    def test_the_context_member_is_used_even_when_an_app_made_the_change(self) -> None:
        assert DropboxConnector._sharing_event_member(_event(context=OWNER, actor="app")) == OWNER

    def test_a_user_actor_is_the_fallback(self) -> None:
        actor = ("dbmid:actor", "actor@acme.com")
        assert DropboxConnector._sharing_event_member(_event(context=None, actor="user", actor_member=actor)) == actor

    def test_an_app_change_with_no_member_context_names_nobody(self) -> None:
        assert DropboxConnector._sharing_event_member(_event(context=None, actor="app")) is None


class TestSharingEventsCursor:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("event_type", sorted(SHARING_CHANGE_EVENTS))
    async def test_an_app_made_change_re_reads_the_item_as_its_owner(self, connector, event_type) -> None:
        event = _event(context=OWNER, actor="app", event_type=event_type, asset=_file_asset())
        connector.data_source.team_log_get_events_continue = AsyncMock(return_value=DropboxResponse(
            success=True, data=MagicMock(events=[event], cursor="c2", has_more=False),
        ))
        connector._resync_record_by_external_id = AsyncMock()

        await connector._sync_sharing_changes_with_cursor("key", "c1")

        connector._resync_record_by_external_id.assert_awaited_once_with(
            external_id="id:single", team_member_id=OWNER[0], user_email=OWNER[1], ns_id="ns-home",
        )
        connector.dropbox_cursor_sync_point.update_sync_point.assert_awaited_once_with(
            "key", sync_point_data={"cursor": "c2"}
        )


def _ok(data: object) -> DropboxResponse:
    return DropboxResponse(success=True, data=data)


DOWN = DropboxResponse(success=False, error="InternalServerError(None, 503, 'x')")
NOT_FOUND = DropboxResponse(success=False, error="ApiError('r', GetMetadataError('path', LookupError('not_found', None)))")


def _members(*members: tuple[str, str]) -> DropboxResponse:
    users = [SimpleNamespace(user=SimpleNamespace(team_member_id=member_id, account_id=f"dbid:{member_id}", email=email),
                             access_type=SimpleNamespace(_tag="viewer"), is_inherited=False)
             for member_id, email in members]
    return _ok(SimpleNamespace(users=users, groups=[], invitees=[], cursor=None))


class TestFileThatCouldNotBeReadAgain:
    """Dropbox lists an event once: a file whose members were not read after it stays queued until they are."""

    KEPT = ("dbmid:kept", "kept@acme.com")
    REMOVED = "dbmid:removed"

    @pytest.fixture
    def saved(self, connector) -> SimpleNamespace:
        """The stored cursor and queue; a write replaces each whole."""
        stored = SimpleNamespace(cursor="c1", owed=[])

        async def read(key: str) -> dict[str, object]:
            return {"externalIds": list(stored.owed)} if key == OWED_FILE_READS_KEY else {"cursor": stored.cursor}

        async def write(key: str, sync_point_data: dict[str, object]) -> None:
            if key == OWED_FILE_READS_KEY:
                assert sync_point_data["keepOnFullSync"] is True
                stored.owed = list(sync_point_data["externalIds"])
            else:
                stored.cursor = sync_point_data["cursor"]

        connector.dropbox_cursor_sync_point.read_sync_point = read
        connector.dropbox_cursor_sync_point.update_sync_point = write
        return stored

    @pytest.fixture
    def source(self, connector, saved) -> AsyncMock:
        """One removal event on a stored file in its owner's home; nothing new after it."""
        when = datetime(2026, 1, 1, tzinfo=timezone.utc)
        entry = FileMetadata(name="a.txt", id="id:single", path_lower="/a.txt", path_display="/a.txt", rev="0123456789",
                             client_modified=when, server_modified=when, size=3)
        processor = connector.data_entities_processor
        processor.org_id = "org-1"
        processor.get_record_by_external_id = AsyncMock(return_value=SimpleNamespace(
            id="rec-1", record_name="a.txt", external_record_id="id:single", external_record_group_id=OWNER[0],
            external_revision_id="0123456789", parent_external_record_id=None, is_deleted=False,
            weburl="https://www.dropbox.com/scl/fi/a",
        ))
        processor.on_new_records = AsyncMock(side_effect=lambda batch: [record for record, _ in batch])
        processor.on_record_metadata_update = AsyncMock()
        # The stored grants still name the removed member.
        connector._members_with_access = AsyncMock(return_value=[self.REMOVED])

        async def events(cursor: str) -> DropboxResponse:
            new = [_event(context=OWNER, asset=_file_asset())] if cursor == "c1" else []
            return _ok(SimpleNamespace(events=new, cursor="c2", has_more=False))

        connector.data_source.team_log_get_events_continue = events
        connector.data_source.files_get_metadata = AsyncMock(return_value=_ok(entry))
        connector.data_source.sharing_list_file_members = AsyncMock(return_value=_members(self.KEPT))
        return connector.data_source

    @staticmethod
    def _written_grants(connector) -> list[str]:
        (_, grants), = connector.data_entities_processor.on_new_records.await_args.args[0]
        return [grant.external_id for grant in grants]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing", ["files_get_metadata", "sharing_list_file_members"])
    @pytest.mark.parametrize("raises", [False, True])
    async def test_it_is_read_again_on_the_next_run(self, connector, source, saved, failing: str, raises: bool) -> None:
        call = getattr(source, failing)
        call.side_effect = [RuntimeError("timeout") if raises else DOWN]

        await connector._sync_sharing_changes_with_cursor("key", "c1")

        assert (saved.cursor, saved.owed) == ("c2", ["id:single"])
        assert list(connector._health.owed_files) == ["id:single"]
        assert connector._health.source_read, "one file's members say nothing about the rest of Dropbox"
        connector.data_entities_processor.on_new_records.assert_not_awaited()

        call.side_effect = None
        connector._health = SyncHealth()
        await connector._sync_sharing_changes_with_cursor("key", "c2")

        assert self._written_grants(connector) == [self.KEPT[0]]
        assert source.files_get_metadata.await_args.kwargs["team_member_id"] == OWNER[0], "not as the removed member"
        assert (saved.cursor, saved.owed) == ("c2", [])
        assert connector._health.complete

    @pytest.mark.asyncio
    async def test_a_new_event_that_settles_it_in_the_same_run_clears_the_failure(self, connector, source, saved) -> None:
        saved.owed = ["id:single"]
        source.files_get_metadata.side_effect = [DOWN, DOWN, source.files_get_metadata.return_value]

        await connector._sync_sharing_changes_with_cursor("key", "c1")

        assert self._written_grants(connector) == [self.KEPT[0]]
        assert (saved.cursor, saved.owed) == ("c2", [])
        assert connector._health.complete

    @pytest.mark.asyncio
    async def test_it_stays_queued_while_it_cannot_be_written(self, connector, source, saved) -> None:
        saved.cursor, saved.owed = "c2", ["id:single"]
        connector.data_entities_processor.on_new_records.side_effect = RuntimeError("graph down")

        await connector._sync_sharing_changes_with_cursor("key", "c2")

        assert (saved.cursor, saved.owed) == ("c2", ["id:single"])
        assert not connector._health.complete

    @pytest.mark.asyncio
    async def test_it_stays_queued_when_the_schema_refused_the_write(self, connector, source, saved) -> None:
        saved.cursor, saved.owed = "c2", ["id:single"]
        # A refused record is left out of the answer; nothing is raised.
        connector.data_entities_processor.on_new_records.side_effect = lambda _batch: []

        await connector._sync_sharing_changes_with_cursor("key", "c2")

        connector.data_entities_processor.on_new_records.assert_awaited_once()
        assert saved.owed == ["id:single"]
        assert not connector._health.complete
        assert connector._health.source_read

    @pytest.mark.asyncio
    async def test_it_stays_queued_when_the_licence_lapses_before_the_write(self, connector, source, saved) -> None:
        saved.cursor, saved.owed = "c2", ["id:single"]
        processor = connector.data_entities_processor

        def lapsed(batch: list) -> list:
            # The record is saved, its grants are left as stored, and every later question gets the same answer.
            processor.skips_permission_writes.return_value = True
            return [record for record, _ in batch]

        processor.on_new_records.side_effect = lapsed

        await connector._sync_sharing_changes_with_cursor("key", "c2")

        processor.on_new_records.assert_awaited_once()
        assert saved.owed == ["id:single"]

    @pytest.mark.asyncio
    async def test_a_file_put_in_the_trash_during_the_read_stays_queued(self, connector, source, saved) -> None:
        saved.cursor, saved.owed = "c2", ["id:single"]
        processor = connector.data_entities_processor
        stored = processor.get_record_by_external_id.return_value

        async def trashed_meanwhile(_records: list) -> None:
            # The write passes over a record in the trash without raising.
            stored.is_deleted = True

        processor.on_new_records.side_effect = trashed_meanwhile

        await connector._sync_sharing_changes_with_cursor("key", "c2")

        processor.on_new_records.assert_awaited_once()
        assert saved.owed == ["id:single"]

    @pytest.mark.asyncio
    async def test_a_member_who_can_still_open_it_is_found_after_those_who_cannot(self, connector, source, saved) -> None:
        saved.cursor, saved.owed = "c2", ["id:single"]
        connector.data_entities_processor.get_record_by_external_id.return_value.external_record_group_id = "ns-1"
        connector._members_with_access = AsyncMock(return_value=[self.REMOVED, self.KEPT[0]])
        readable = source.files_get_metadata.return_value
        source.files_get_metadata.side_effect = [NOT_FOUND, readable]

        await connector._sync_sharing_changes_with_cursor("key", "c2")

        assert [c.kwargs["team_member_id"] for c in source.files_get_metadata.await_args_list] == [self.REMOVED, self.KEPT[0]]
        assert self._written_grants(connector) == [self.KEPT[0]]
        assert saved.owed == []

    @pytest.mark.asyncio
    async def test_a_member_who_can_open_it_but_not_read_its_members_is_passed_over(self, connector, source, saved) -> None:
        saved.cursor, saved.owed = "c2", ["id:single"]
        connector._members_with_access = AsyncMock(return_value=[self.KEPT[0]])
        source.sharing_list_file_members.side_effect = [DOWN, source.sharing_list_file_members.return_value]

        await connector._sync_sharing_changes_with_cursor("key", "c2")

        assert self._written_grants(connector) == [self.KEPT[0]]
        assert saved.owed == []
        assert connector._health.complete

    @pytest.mark.asyncio
    async def test_a_refused_write_is_not_tried_again_as_another_member(self, connector, source, saved) -> None:
        saved.cursor, saved.owed = "c2", ["id:single"]
        connector._members_with_access = AsyncMock(return_value=[self.KEPT[0]])
        connector.data_entities_processor.on_new_records.side_effect = lambda _batch: []

        await connector._sync_sharing_changes_with_cursor("key", "c2")

        connector.data_entities_processor.on_new_records.assert_awaited_once()
        assert saved.owed == ["id:single"]

    @pytest.mark.asyncio
    async def test_the_queue_is_saved_before_the_cursor(self, connector, source, saved) -> None:
        """Cut off between the two, the event is listed again; the other way round it would be lost."""
        source.files_get_metadata.return_value = DOWN
        connector.dropbox_cursor_sync_point.update_sync_point = AsyncMock(side_effect=RuntimeError("graph down"))

        with pytest.raises(RuntimeError):
            await connector._sync_sharing_changes_with_cursor("key", "c1")

        assert connector.dropbox_cursor_sync_point.update_sync_point.await_args.args[0] == OWED_FILE_READS_KEY
        assert saved.cursor == "c1"

    @pytest.mark.asyncio
    async def test_a_file_that_is_not_stored_is_neither_read_nor_queued(self, connector, source, saved) -> None:
        connector.data_entities_processor.get_record_by_external_id.return_value = None

        await connector._sync_sharing_changes_with_cursor("key", "c1")

        source.files_get_metadata.assert_not_awaited()
        assert (saved.cursor, saved.owed) == ("c2", [])
        assert connector._health.complete

    @pytest.mark.asyncio
    async def test_a_file_in_the_trash_waits_without_failing_the_run(self, connector, source, saved) -> None:
        connector.data_entities_processor.get_record_by_external_id.return_value.is_deleted = True
        source.files_get_metadata.return_value = NOT_FOUND

        await connector._sync_sharing_changes_with_cursor("key", "c1")
        await connector._sync_sharing_changes_with_cursor("key", "c2")

        source.files_get_metadata.assert_awaited_once()
        assert (saved.cursor, saved.owed) == ("c2", ["id:single"])
        assert connector._health.complete

    @pytest.mark.asyncio
    @pytest.mark.parametrize("new_cursor", [True, False])
    async def test_a_cursor_reset_keeps_the_queue(self, connector, source, saved, new_cursor: bool) -> None:
        saved.owed = ["id:single"]
        source.files_get_metadata.return_value = DOWN
        source.team_log_get_events_continue = AsyncMock(return_value=DropboxResponse(
            success=False, error="GetTeamEventsContinueError('bad_cursor', None)"))
        source.team_log_get_events = AsyncMock(return_value=_ok(SimpleNamespace(cursor="new")) if new_cursor else DOWN)

        await connector._sync_sharing_changes_with_cursor("key", "c1")

        assert (saved.cursor, saved.owed) == ("new" if new_cursor else "c1", ["id:single"])


class TestFolderEvent:
    @pytest.mark.asyncio
    async def test_a_shared_folder_event_re_reads_its_record_group_as_the_member(self, connector) -> None:
        asset = MagicMock()
        asset.is_file.return_value = False
        asset.is_folder.return_value = True
        asset.get_folder.return_value = MagicMock(path=MagicMock(namespace_relative=MagicMock(ns_id="13667846609")))
        event = _event(context=OWNER, actor="app", asset=asset)
        connector.data_source.team_log_get_events_continue = AsyncMock(return_value=DropboxResponse(
            success=True, data=MagicMock(events=[event], cursor="c2", has_more=False),
        ))
        connector.data_source.sharing_get_folder_metadata = AsyncMock(return_value=DropboxResponse(
            success=True,
            data=MagicMock(shared_folder_id="13667846609", parent_shared_folder_id=None,
                           access_type=MagicMock(_tag="owner"), is_team_folder=False),
        ))
        connector.data_source.sharing_get_folder_metadata.return_value.data.name = "v2-open"
        connector._sync_shared_folder_groups = AsyncMock()
        connector._resync_record_by_external_id = AsyncMock()

        await connector._sync_sharing_changes_with_cursor("key", "c1")

        connector.data_source.sharing_get_folder_metadata.assert_awaited_once_with(
            shared_folder_id="13667846609", team_member_id=OWNER[0],
        )
        plan = connector._sync_shared_folder_groups.await_args.args[0]
        assert list(plan) == ["13667846609"]
        assert (plan["13667846609"].name, plan["13667846609"].syncer) == ("v2-open", OWNER[0])
        connector._resync_record_by_external_id.assert_not_called()
