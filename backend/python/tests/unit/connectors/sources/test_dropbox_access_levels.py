"""Dropbox access levels and shared-folder members, as the Dropbox API documents them.

AccessLevel (https://github.com/dropbox/dropbox-api-spec/blob/master/sharing_folders.stone, and the official SDK's
``dropbox/sharing.py``, which adds ``traverse``, ``no_access`` and the catch-all ``other``): only owner, editor, viewer
and viewer_no_comment open an item's content. ``SharedFolderMembers`` pages with ``cursor`` ("Present if there are
additional shared folder members that have not been returned yet"); it has no ``has_more``.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from dropbox.files import FileMetadata

from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
    _requests_index_event,
)
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.models.entities import AppUser, Record, RecordType
from app.models.permission import PermissionType
from app.sources.client.dropbox.dropbox_ import DropboxResponse
from tests.support.log_capture import logged_line

pytestmark = pytest.mark.asyncio

LOGGER_NAME = "test.dropbox.access"
WHEN = datetime(2026, 1, 1, tzinfo=timezone.utc)


def ok(data: object) -> DropboxResponse:
    return DropboxResponse(success=True, data=data)


def fail(error: str) -> DropboxResponse:
    return DropboxResponse(success=False, error=error)


def user(email: str, level: str | None, *, inherited: bool = False) -> SimpleNamespace:
    access = None if level is None else SimpleNamespace(_tag=level)
    return SimpleNamespace(
        access_type=access, is_inherited=inherited,
        user=SimpleNamespace(email=email, account_id=f"dbid:{email}", team_member_id=f"dbmid:{email}"),
    )


def group(group_id: str, level: str) -> SimpleNamespace:
    return SimpleNamespace(access_type=SimpleNamespace(_tag=level), is_inherited=False, group=SimpleNamespace(group_id=group_id))


def invitee(email: str, level: str | None) -> SimpleNamespace:
    access = None if level is None else SimpleNamespace(_tag=level)
    return SimpleNamespace(access_type=access, is_inherited=False, invitee=SimpleNamespace(email=email))


def members(users=(), groups=(), invitees=(), cursor: str | None = None) -> DropboxResponse:
    return ok(SimpleNamespace(users=list(users), groups=list(groups), invitees=list(invitees), cursor=cursor))


def file_entry(item_id: str = "id:a", *, explicit: bool = True, rev: str = "0123456789") -> FileMetadata:
    entry = FileMetadata(name=f"{item_id[3:]}.txt", id=item_id, path_lower=f"/{item_id[3:]}.txt",
                         path_display=f"/{item_id[3:]}.txt", rev=rev, client_modified=WHEN, server_modified=WHEN, size=3)
    entry.has_explicit_shared_members = explicit
    return entry


@pytest.fixture
def team() -> DropboxConnector:
    with patch("app.connectors.sources.dropbox.connector.DropboxApp"):
        conn = DropboxConnector(logging.getLogger(LOGGER_NAME), MagicMock(), MagicMock(), AsyncMock(), "dbx-1", "team", "admin")
    conn.sync_filters = FilterCollection()
    conn.indexing_filters = FilterCollection()
    conn.data_source = AsyncMock()
    conn.data_source.sharing_create_shared_link_with_settings = AsyncMock(
        return_value=ok(SimpleNamespace(url="https://www.dropbox.com/scl/fi/x")))
    conn.dropbox_cursor_sync_point = AsyncMock()
    conn.dropbox_cursor_sync_point.read_sync_point = AsyncMock(return_value={})
    conn.source_accounts = MagicMock(before_grants=AsyncMock(return_value=True), ensure_loaded=AsyncMock())
    p = conn.data_entities_processor
    p.org_id = "org-1"
    p.skips_permission_writes = AsyncMock(return_value=False)
    for name in ("on_new_records", "on_record_metadata_update", "on_record_content_update", "on_new_record_groups"):
        setattr(p, name, AsyncMock())
    p.get_record_by_external_id = AsyncMock(return_value=None)
    p.get_records_by_file_path = AsyncMock(return_value=[])
    p.get_file_record_by_id = AsyncMock(return_value=None)
    p.get_records_in_record_group = AsyncMock(return_value=[])
    p.on_records_deleted_cascade = AsyncMock(return_value={"success": True})
    return conn


def grants_by_email(grants: list) -> dict[str, PermissionType]:
    return {(g.email or g.external_id): g.type for g in grants}


class TestFileMembers:
    @pytest.mark.parametrize("level", ["traverse", "no_access", "other", "a_level_added_later"])
    async def test_a_level_that_opens_no_content_grants_nothing(self, team: DropboxConnector, level: str) -> None:
        team.data_source.sharing_list_file_members = AsyncMock(return_value=members(
            users=[user("ann@x.com", level), user("ben@x.com", "viewer")], groups=[group("g-1", level)],
            invitees=[invitee("cid@y.com", level)],
        ))

        grants = await team._convert_dropbox_permissions_to_permissions("id:a", is_file=True, team_member_id="dbmid:a")

        assert grants_by_email(grants) == {"ben@x.com": PermissionType.READ}
        assert "ann@x.com" in grants.covered_emails, "still a member Dropbox listed"

    async def test_each_documented_level_grants_its_role(self, team: DropboxConnector) -> None:
        team.data_source.sharing_list_file_members = AsyncMock(return_value=members(users=[
            user("o@x.com", "owner"), user("e@x.com", "editor"), user("v@x.com", "viewer"), user("n@x.com", "viewer_no_comment"),
        ]))

        grants = await team._convert_dropbox_permissions_to_permissions("id:a", is_file=True, team_member_id="dbmid:a")

        assert grants_by_email(grants) == {
            "o@x.com": PermissionType.OWNER, "e@x.com": PermissionType.WRITE,
            "v@x.com": PermissionType.READ, "n@x.com": PermissionType.READ,
        }

    async def test_an_invitee_without_an_access_level_grants_nothing(self, team: DropboxConnector) -> None:
        team.data_source.sharing_list_file_members = AsyncMock(return_value=members(invitees=[invitee("cid@y.com", None)]))

        grants = await team._convert_dropbox_permissions_to_permissions("id:a", is_file=True, team_member_id="dbmid:a")

        assert list(grants) == []

    async def test_an_unknown_level_is_logged_once_per_run_and_traverse_only_at_debug(
        self, team: DropboxConnector, caplog: pytest.LogCaptureFixture,
    ) -> None:
        team.data_source.sharing_list_file_members = AsyncMock(return_value=members(
            users=[user("ann@x.com", "other"), user("ben@x.com", "traverse")]))
        caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)

        for item in ("id:a", "id:b"):
            await team._convert_dropbox_permissions_to_permissions(item, is_file=True, team_member_id="dbmid:a")

        line = logged_line(caplog.records, logging.WARNING, "dropbox.access_level_unmapped")
        assert line.access_level == "other"
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING and getattr(r, "access_level", None) == "traverse"]
        assert all("ann@x.com" not in r.getMessage() for r in caplog.records)


class TestTeamFolderCreated:
    admin = AppUser(app_name=Connectors.DROPBOX, connector_id="dbx-1", source_user_id="dbmid:admin",
                    full_name="Admin", email="admin@x.com", source_role="team_admin")

    async def test_members_on_every_page_are_granted(self, team: DropboxConnector) -> None:
        team.data_source.sharing_list_folder_members = AsyncMock(return_value=members(users=[user("ann@x.com", "editor")], cursor="c1"))
        team.data_source.sharing_list_folder_members_continue = AsyncMock(
            return_value=members(users=[user("ben@x.com", "viewer")], groups=[group("g-1", "owner")]))

        await team._create_and_sync_single_record_group("ns:1", "Projects", self.admin)

        ((_, grants),) = team.data_entities_processor.on_new_record_groups.await_args.args[0]
        assert grants_by_email(grants) == {
            "ann@x.com": PermissionType.WRITE, "ben@x.com": PermissionType.READ, "g-1": PermissionType.OWNER,
        }
        assert team.data_source.sharing_list_folder_members.await_args.kwargs["as_admin"] is True
        team.data_source.sharing_list_folder_members_continue.assert_awaited_once_with(
            cursor="c1", team_member_id="dbmid:admin", as_admin=True)

    async def test_a_member_with_a_level_that_opens_nothing_is_not_granted(self, team: DropboxConnector) -> None:
        team.data_source.sharing_list_folder_members = AsyncMock(return_value=members(
            users=[user("ann@x.com", "traverse"), user("ben@x.com", "viewer")], groups=[group("g-1", "no_access")]))

        await team._create_and_sync_single_record_group("ns:1", "Projects", self.admin)

        ((_, grants),) = team.data_entities_processor.on_new_record_groups.await_args.args[0]
        assert grants_by_email(grants) == {"ben@x.com": PermissionType.READ}

    async def test_a_later_page_that_fails_writes_no_partial_member_list(self, team: DropboxConnector) -> None:
        team.data_source.sharing_list_folder_members = AsyncMock(return_value=members(users=[user("ann@x.com", "editor")], cursor="c1"))
        team.data_source.sharing_list_folder_members_continue = AsyncMock(return_value=fail("InternalServerError(None, 503, 'x')"))

        await team._create_and_sync_single_record_group("ns:1", "Projects", self.admin)

        for call in team.data_entities_processor.on_new_record_groups.await_args_list:
            ((_, grants),) = call.args[0]
            assert grants is None, "a member list cut short never replaces the stored one"


class TestListingVersion:
    """Stored file grants written before these levels were read as documented are read again once: every namespace
    is listed from the start when its current listing key holds no cursor."""

    @pytest.mark.parametrize("stored", [
        {"drive/users_v3/dbmid:a": "c3"}, {"drive/users_v2/dbmid:a": "c2"}, {},
    ], ids=["v3 cursor only", "v2 cursor only", "nothing stored"])
    async def test_a_namespace_without_a_current_cursor_is_listed_from_the_start(
        self, team: DropboxConnector, stored: dict[str, str],
    ) -> None:
        async def read(key: str) -> dict:
            return {"cursor": stored[key]} if key in stored else {}
        team.dropbox_cursor_sync_point.read_sync_point = AsyncMock(side_effect=read)
        team.data_source.files_list_folder = AsyncMock(return_value=ok(SimpleNamespace(entries=[], cursor="c4", has_more=False)))

        with patch("app.connectors.sources.dropbox.connector.generate_record_sync_point_key",
                   side_effect=lambda kind, group, context: f"drive/{group}/{context}"):
            await team._sync_namespace("dbmid:a", "a@x.com", None, frozenset())

        team.data_source.files_list_folder.assert_awaited_once()
        team.data_source.files_list_folder_continue.assert_not_awaited()
        saved_keys = {call.args[0] for call in team.dropbox_cursor_sync_point.update_sync_point.await_args_list}
        assert saved_keys == {"drive/users_v4/dbmid:a"}

    async def test_a_current_cursor_continues(self, team: DropboxConnector) -> None:
        async def read(key: str) -> dict:
            return {"cursor": "c4"} if key == "drive/users_v4/dbmid:a" else {}
        team.dropbox_cursor_sync_point.read_sync_point = AsyncMock(side_effect=read)
        team.data_source.files_list_folder_continue = AsyncMock(return_value=ok(SimpleNamespace(entries=[], cursor="c5", has_more=False)))

        with patch("app.connectors.sources.dropbox.connector.generate_record_sync_point_key",
                   side_effect=lambda kind, group, context: f"drive/{group}/{context}"):
            await team._sync_namespace("dbmid:a", "a@x.com", None, frozenset())

        team.data_source.files_list_folder.assert_not_awaited()

    async def test_the_relisting_reads_members_only_of_files_with_members_of_their_own(self, team: DropboxConnector) -> None:
        team.data_source.files_list_folder = AsyncMock(return_value=ok(SimpleNamespace(
            entries=[file_entry("id:own", explicit=True), file_entry("id:none", explicit=False)], cursor="c4", has_more=False)))
        team.data_source.sharing_list_file_members = AsyncMock(return_value=members(users=[user("ann@x.com", "viewer")]))

        await team._sync_namespace("dbmid:a", "a@x.com", None, frozenset())

        assert [c.kwargs["file"] for c in team.data_source.sharing_list_file_members.await_args_list] == ["id:own"]

    async def test_an_unchanged_file_listed_again_asks_for_no_indexing(self, team: DropboxConnector) -> None:
        stored = Record(
            id="rec-1", org_id="org-1", record_name="own.txt", record_type=RecordType.FILE, external_record_id="id:own",
            external_revision_id="0123456789", version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.DROPBOX,
            connector_id="dbx-1", external_record_group_id="dbmid:a", parent_external_record_id=None,
            indexing_status=ProgressStatus.COMPLETED.value, md5_hash="stored-md5",
        )
        team.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stored)
        team.data_source.files_list_folder = AsyncMock(return_value=ok(SimpleNamespace(
            entries=[file_entry("id:own")], cursor="c4", has_more=False)))
        team.data_source.sharing_list_file_members = AsyncMock(return_value=members(users=[user("ann@x.com", "viewer")]))

        await team._sync_namespace("dbmid:a", "a@x.com", None, frozenset())

        ((record, grants),) = team.data_entities_processor.on_new_records.await_args.args[0]
        assert grants_by_email(grants) == {"ann@x.com": PermissionType.READ}
        # The row the earlier listing wrote for the same file: the same fields, indexed.
        written_before = record.model_copy(update={"indexing_status": ProgressStatus.COMPLETED.value, "md5_hash": "stored-md5"})
        store = AsyncMock()
        store.get_record_by_external_id = AsyncMock(return_value=written_before)
        store.get_record_group_by_external_id = AsyncMock(return_value=None)
        processor = DataSourceEntitiesProcessor(MagicMock(), MagicMock(), AsyncMock())
        processor.org_id = "org-1"
        processed, _ = await processor._process_record(record, [], store)
        assert not _requests_index_event(processed)
        assert processed.indexing_status == ProgressStatus.COMPLETED.value
