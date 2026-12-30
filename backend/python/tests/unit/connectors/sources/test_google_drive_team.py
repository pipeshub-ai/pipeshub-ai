"""Full coverage tests for GoogleDriveTeamConnector."""

import asyncio
import io
import logging
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from fastapi import HTTPException
from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    ExtensionTypes,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterOperator,
    IndexingFilterKey,
    SyncFilterKey,
)
from app.connectors.sources.google.drive.team.connector import GoogleDriveTeamConnector
from app.connectors.sources.google.drive.team.drive_access import permission_is_direct
from app.connectors.sources.google.drive.team.user_status import UserStatusChange
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.models.entities import (
    AppUser,
    AppUserGroup,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from tests.unit.connectors.sources.microsoft.source_accounts_stub import (
    stub_source_accounts,
)


def _make_logger():
    log = logging.getLogger("test_drive_team_fc")
    log.setLevel(logging.DEBUG)
    return log


def _make_mock_tx_store(existing_record=None, user_with_perm=None, user_by_id=None):
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=existing_record)
    tx.create_record_relation = AsyncMock()
    tx.get_first_user_with_permission_to_node = AsyncMock(return_value=user_with_perm)
    tx.get_user_by_user_id = AsyncMock(return_value=user_by_id)
    return tx


def _make_mock_data_store_provider(existing_record=None, user_with_perm=None, user_by_id=None):
    tx = _make_mock_tx_store(existing_record, user_with_perm, user_by_id)
    provider = MagicMock()

    @asynccontextmanager
    async def _transaction():
        yield tx

    provider.transaction = _transaction
    provider._tx_store = tx
    return provider


def _make_google_user(email="user@example.com", user_id="guser-1", full_name="Test User",
                      suspended=False, creation_time="2024-01-01T00:00:00.000Z",
                      organizations=None, given_name="Test", family_name="User"):
    return {
        "id": user_id,
        "primaryEmail": email,
        "name": {"fullName": full_name, "givenName": given_name, "familyName": family_name},
        "suspended": suspended,
        "creationTime": creation_time,
        "organizations": organizations if organizations is not None else [{"title": "Engineer"}],
    }


def _make_file_metadata(
    file_id="file-1", name="test.txt", mime_type="text/plain",
    created_time="2025-01-01T00:00:00Z", modified_time="2025-01-15T00:00:00Z",
    parents=None, shared=False, head_revision_id="rev-1", file_extension="txt",
    size=1024, owners=None, version=None,
):
    meta = {
        "id": file_id, "name": name, "mimeType": mime_type,
        "createdTime": created_time, "modifiedTime": modified_time,
        "shared": shared, "headRevisionId": head_revision_id,
        "fileExtension": file_extension, "size": size,
        "webViewLink": f"https://drive.google.com/file/d/{file_id}/view",
    }
    if parents is not None:
        meta["parents"] = parents
    if owners is not None:
        meta["owners"] = owners
    if version is not None:
        meta["version"] = version
    return meta


def _make_record(record_id="rec-1", external_id="file-1", record_name="test.txt",
                 external_record_group_id="drive-1", version=0,
                 external_revision_id="rev-1", parent_external_record_id=None,
                 indexing_status=None, extraction_status=None):
    r = MagicMock(spec=Record)
    r.id = record_id
    r.external_record_id = external_id
    r.record_name = record_name
    r.external_record_group_id = external_record_group_id
    r.version = version
    r.external_revision_id = external_revision_id
    r.parent_external_record_id = parent_external_record_id
    r.parsing_status = None
    r.indexing_status = indexing_status
    r.extraction_status = extraction_status
    r.record_type = RecordType.FILE
    r.connector_id = "drive-fc-1"
    r.mime_type = "text/plain"
    return r


class TestInit:
    @pytest.mark.asyncio
    async def test_init_no_config(self, connector):
        connector.config_service.get_config = AsyncMock(return_value=None)
        result = await connector.init()
        assert result is False

    @pytest.mark.asyncio
    async def test_init_no_auth(self, connector):
        connector.config_service.get_config = AsyncMock(return_value={"auth": {}})
        with pytest.raises(ValueError, match="Service account credentials not found"):
            await connector.init()

    @pytest.mark.asyncio
    async def test_init_no_admin_email(self, connector):
        connector.config_service.get_config = AsyncMock(return_value={
            "auth": {"type": "service_account"}
        })
        with pytest.raises(ValueError, match="Admin email not found"):
            await connector.init()


class TestRunSync:
    @pytest.mark.asyncio
    async def test_run_sync_orchestrates(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(FilterCollection(), FilterCollection()),
        ):
            connector._sync_users = AsyncMock()
            connector._sync_user_groups = AsyncMock()
            connector._sync_record_groups = AsyncMock(return_value=[])
            connector._process_users_in_batches = AsyncMock()
            connector.synced_users = []
            await connector.run_sync()
            connector._sync_users.assert_awaited_once()
            connector._sync_user_groups.assert_awaited_once()
            connector._sync_record_groups.assert_awaited_once()
            connector._process_users_in_batches.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_sync_error_propagates(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(FilterCollection(), FilterCollection()),
        ):
            connector._sync_users = AsyncMock(side_effect=RuntimeError("boom"))
            with pytest.raises(RuntimeError, match="boom"):
                await connector.run_sync()


class TestSyncUsers:
    @pytest.mark.asyncio
    async def test_sync_users_no_admin_source(self, connector):
        connector.admin_data_source = None
        with pytest.raises(ValueError, match="Admin data source not initialized"):
            await connector._sync_users()

    @pytest.mark.asyncio
    async def test_sync_users_empty(self, connector):
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": []})
        await connector._sync_users()
        assert connector.synced_users == []

    @pytest.mark.asyncio
    async def test_sync_users_pagination(self, connector):
        page1 = [_make_google_user(email="u1@t.com", user_id="u1")]
        page2 = [_make_google_user(email="u2@t.com", user_id="u2")]
        connector.admin_data_source.users_list = AsyncMock(side_effect=[
            {"users": page1, "nextPageToken": "tok2"},
            {"users": page2},
        ])
        await connector._sync_users()
        assert len(connector.synced_users) == 2
        connector.data_entities_processor.on_new_app_users.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_users_skip_no_email(self, connector):
        no_email_user = {"id": "u1", "name": {"fullName": "No Email"}}
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": [no_email_user]})
        await connector._sync_users()
        assert connector.synced_users == []

    @pytest.mark.asyncio
    async def test_sync_users_suspended(self, connector):
        user = _make_google_user(suspended=True)
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await connector._sync_users()
        assert connector.synced_users[0].is_active is False

    @pytest.mark.asyncio
    async def test_sync_users_name_fallback_given_family(self, connector):
        user = {
            "id": "u1", "primaryEmail": "u@t.com",
            "name": {"givenName": "First", "familyName": "Last"},
            "creationTime": "2024-01-01T00:00:00.000Z",
        }
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await connector._sync_users()
        assert connector.synced_users[0].full_name == "First Last"

    @pytest.mark.asyncio
    async def test_sync_users_name_fallback_email(self, connector):
        user = {
            "id": "u1", "primaryEmail": "u@t.com",
            "name": {},
            "creationTime": "2024-01-01T00:00:00.000Z",
        }
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await connector._sync_users()
        assert connector.synced_users[0].full_name == "u@t.com"

    @pytest.mark.asyncio
    async def test_sync_users_bad_creation_time(self, connector):
        user = _make_google_user()
        user["creationTime"] = "not-a-date"
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await connector._sync_users()
        assert connector.synced_users[0].source_created_at is None

    @pytest.mark.asyncio
    async def test_sync_users_page_error_propagates(self, connector):
        connector.admin_data_source.users_list = AsyncMock(side_effect=RuntimeError("api err"))
        with pytest.raises(RuntimeError, match="api err"):
            await connector._sync_users()


class TestSyncUserGroups:
    @pytest.mark.asyncio
    async def test_sync_user_groups_no_admin(self, connector):
        connector.admin_data_source = None
        with pytest.raises(ValueError, match="Admin data source not initialized"):
            await connector._sync_user_groups()

    @pytest.mark.asyncio
    async def test_sync_user_groups_empty(self, connector):
        connector.admin_data_source.groups_list = AsyncMock(return_value={"groups": []})
        await connector._sync_user_groups()

    @pytest.mark.asyncio
    async def test_sync_user_groups_with_groups(self, connector):
        connector.admin_data_source.groups_list = AsyncMock(return_value={
            "groups": [{"email": "grp@t.com", "name": "Grp"}]
        })
        connector._process_group = AsyncMock()
        await connector._sync_user_groups()
        connector._process_group.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_user_groups_continues_on_group_error(self, connector):
        connector.admin_data_source.groups_list = AsyncMock(return_value={
            "groups": [
                {"email": "g1@t.com", "name": "G1"},
                {"email": "g2@t.com", "name": "G2"},
            ]
        })
        connector._process_group = AsyncMock(side_effect=[RuntimeError("fail"), None])
        await connector._sync_user_groups()
        assert connector._process_group.await_count == 2

    @pytest.mark.asyncio
    async def test_sync_user_groups_pagination(self, connector):
        connector.admin_data_source.groups_list = AsyncMock(side_effect=[
            {"groups": [{"email": "g1@t.com", "name": "G1"}], "nextPageToken": "tok"},
            {"groups": [{"email": "g2@t.com", "name": "G2"}]},
        ])
        connector._process_group = AsyncMock()
        await connector._sync_user_groups()
        assert connector._process_group.await_count == 2


class TestProcessGroup:
    @pytest.mark.asyncio
    async def test_process_group_no_email(self, connector):
        await connector._process_group({"name": "No Email Group"})
        connector.data_entities_processor.on_new_user_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_process_group_with_members(self, connector):
        connector._fetch_group_members = AsyncMock(return_value=[
            {"type": "USER", "email": "m1@t.com", "id": "m1"},
        ])
        group = {"email": "grp@t.com", "name": "Grp", "creationTime": "2024-01-01T00:00:00.000Z"}
        await connector._process_group(group)
        connector.data_entities_processor.on_new_user_groups.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_process_group_no_user_members(self, connector):
        connector._fetch_group_members = AsyncMock(return_value=[
            {"type": "GROUP", "email": "sub@t.com", "id": "g1"},
        ])
        group = {"email": "grp@t.com", "name": "Grp"}
        await connector._process_group(group)
        # Stored all the same, with no direct user members.
        connector.data_entities_processor.on_new_user_groups.assert_awaited_once()
        [(_, members)] = connector.data_entities_processor.on_new_user_groups.call_args[0][0]
        assert members == []

    @pytest.mark.asyncio
    async def test_process_group_member_lookup_in_synced_users(self, connector):
        connector.synced_users = [
            AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c1", source_user_id="m1",
                    email="m1@t.com", full_name="Member One", source_created_at=1000, is_active=True)
        ]
        connector._fetch_group_members = AsyncMock(return_value=[
            {"type": "USER", "email": "m1@t.com", "id": "m1"},
        ])
        group = {"email": "grp@t.com", "name": "Grp"}
        await connector._process_group(group)
        args = connector.data_entities_processor.on_new_user_groups.call_args[0][0]
        _, members = args[0]
        assert members[0].full_name == "Member One"

    @pytest.mark.asyncio
    async def test_process_group_name_fallback_email(self, connector):
        connector._fetch_group_members = AsyncMock(return_value=[
            {"type": "USER", "email": "m@t.com", "id": "m1"},
        ])
        group = {"email": "grp@t.com", "name": ""}
        await connector._process_group(group)
        args = connector.data_entities_processor.on_new_user_groups.call_args[0][0]
        user_group, _ = args[0]
        assert user_group.name == "grp@t.com"

    @pytest.mark.asyncio
    async def test_process_group_skip_member_no_email(self, connector):
        connector._fetch_group_members = AsyncMock(return_value=[
            {"type": "USER", "id": "m1"},
        ])
        group = {"email": "grp@t.com", "name": "Grp"}
        await connector._process_group(group)
        # Stored all the same, with no direct user members.
        connector.data_entities_processor.on_new_user_groups.assert_awaited_once()
        [(_, members)] = connector.data_entities_processor.on_new_user_groups.call_args[0][0]
        assert members == []


class TestFetchGroupMembers:
    @pytest.mark.asyncio
    async def test_fetch_group_members_pagination(self, connector):
        connector.admin_data_source.members_list = AsyncMock(side_effect=[
            {"members": [{"id": "m1"}], "nextPageToken": "tok"},
            {"members": [{"id": "m2"}]},
        ])
        result = await connector._fetch_group_members("grp@t.com")
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_fetch_group_members_empty(self, connector):
        connector.admin_data_source.members_list = AsyncMock(return_value={"members": []})
        result = await connector._fetch_group_members("grp@t.com")
        assert result == []

    @pytest.mark.asyncio
    async def test_fetch_group_members_error(self, connector):
        connector.admin_data_source.members_list = AsyncMock(side_effect=RuntimeError("err"))
        with pytest.raises(RuntimeError):
            await connector._fetch_group_members("grp@t.com")


class TestMapDriveRoleToPermissionType:
    def test_owner(self, connector):
        assert connector._map_drive_role_to_permission_type("owner") == PermissionType.OWNER

    def test_organizer(self, connector):
        assert connector._map_drive_role_to_permission_type("organizer") == PermissionType.OWNER

    def test_writer(self, connector):
        assert connector._map_drive_role_to_permission_type("writer") == PermissionType.WRITE

    def test_fileorganizer(self, connector):
        assert connector._map_drive_role_to_permission_type("fileOrganizer") == PermissionType.WRITE

    def test_commenter(self, connector):
        assert connector._map_drive_role_to_permission_type("commenter") == PermissionType.READ

    def test_reader(self, connector):
        assert connector._map_drive_role_to_permission_type("reader") == PermissionType.READ

    def test_unknown_defaults_read(self, connector):
        assert connector._map_drive_role_to_permission_type("bizarre") == PermissionType.READ


class TestMapDrivePermissionTypeToEntityType:
    def test_user(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("user") == EntityType.USER

    def test_group(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("group") == EntityType.GROUP

    def test_domain(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("domain") is None

    def test_unknown_defaults_user(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("xyz") == EntityType.USER


class TestFetchPermissions:
    @pytest.mark.asyncio
    async def test_fetch_permissions_basic(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "reader", "type": "user", "emailAddress": "u@t.com"},
            ]
        })
        perms, is_fallback, _ = await connector._fetch_permissions("file-1")
        assert len(perms) == 1
        assert perms[0].type == PermissionType.READ
        assert not is_fallback

    @pytest.mark.asyncio
    async def test_fetch_permissions_skips_deleted(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "reader", "type": "user", "emailAddress": "u@t.com", "deleted": True},
            ]
        })
        perms, _, _ = await connector._fetch_permissions("file-1")
        assert len(perms) == 0

    @pytest.mark.asyncio
    async def test_fetch_permissions_drive_http_error_raises(self, connector):
        resp = MagicMock()
        resp.status = 500
        http_err = HttpError(resp, b"Server Error")
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_err)
        with pytest.raises(HttpError):
            await connector._fetch_permissions("drive-1", is_drive=True)

    @pytest.mark.asyncio
    async def test_fetch_permissions_file_403_insufficient_with_user(self, connector):
        resp = MagicMock()
        resp.status = HttpStatusCode.FORBIDDEN.value
        http_err = HttpError(resp, b"Forbidden")
        http_err.error_details = [{"reason": "insufficientFilePermissions"}]
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_err)
        perms, is_fallback, _ = await connector._fetch_permissions("file-1", is_drive=False, user_email="u@t.com")
        assert is_fallback is True
        assert len(perms) == 1
        assert perms[0].email == "u@t.com"

    @pytest.mark.asyncio
    async def test_fetch_permissions_file_403_no_user(self, connector):
        resp = MagicMock()
        resp.status = HttpStatusCode.FORBIDDEN.value
        http_err = HttpError(resp, b"Forbidden")
        http_err.error_details = [{"reason": "insufficientFilePermissions"}]
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_err)
        perms, is_fallback, _ = await connector._fetch_permissions("file-1", is_drive=False)
        assert is_fallback is True, "a failed read keeps the stored grants"
        assert perms == []

    @pytest.mark.asyncio
    async def test_fetch_permissions_file_other_http_error(self, connector):
        resp = MagicMock()
        resp.status = 500
        http_err = HttpError(resp, b"Server Error")
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_err)
        # A failed read is not an empty ACL: it raises, so the item is read again.
        with pytest.raises(HttpError):
            await connector._fetch_permissions("file-1", is_drive=False)

    @pytest.mark.asyncio
    async def test_fetch_permissions_file_generic_error(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=RuntimeError("oops"))
        # A failed read is not an empty ACL: it raises, so the item is read again.
        with pytest.raises(RuntimeError):
            await connector._fetch_permissions("file-1", is_drive=False)

    @pytest.mark.asyncio
    async def test_fetch_permissions_anyone_adds_fallback_for_user(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "reader", "type": "anyone"},
            ]
        })
        perms, is_fallback, _ = await connector._fetch_permissions("file-1", user_email="u@t.com")
        assert is_fallback is True
        assert any(p.email == "u@t.com" for p in perms)

    @pytest.mark.asyncio
    async def test_fetch_permissions_anyone_no_duplicate_for_existing_user(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "reader", "type": "anyone"},
                {"id": "p2", "role": "writer", "type": "user", "emailAddress": "u@t.com"},
            ]
        })
        perms, is_fallback, _ = await connector._fetch_permissions("file-1", user_email="u@t.com")
        assert is_fallback is False

    @pytest.mark.asyncio
    async def test_fetch_permissions_pagination(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=[
            {"permissions": [{"id": "p1", "role": "reader", "type": "user", "emailAddress": "a@t.com"}], "nextPageToken": "tok"},
            {"permissions": [{"id": "p2", "role": "writer", "type": "user", "emailAddress": "b@t.com"}]},
        ])
        perms, _, _ = await connector._fetch_permissions("file-1")
        assert len(perms) == 2

    @pytest.mark.asyncio
    async def test_fetch_permissions_with_custom_data_source(self, connector):
        custom_ds = AsyncMock()
        custom_ds.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "owner", "type": "user", "emailAddress": "x@t.com"}]
        })
        perms, _, _ = await connector._fetch_permissions("file-1", drive_data_source=custom_ds)
        custom_ds.permissions_list.assert_awaited_once()
        assert len(perms) == 1


class TestCreateAndSyncSharedDriveRecordGroup:
    @pytest.mark.asyncio
    async def test_skip_drive_without_id(self, connector):
        await connector._create_and_sync_shared_drive_record_group({"name": "NoDrive"})
        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_record_group(self, connector):
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        drive = {"id": "d1", "name": "Team Drive", "createdTime": "2024-06-01T00:00:00Z"}
        await connector._create_and_sync_shared_drive_record_group(drive)
        connector.data_entities_processor.on_new_record_groups.assert_awaited_once()
        args = connector.data_entities_processor.on_new_record_groups.call_args[0][0]
        rg, perms = args[0]
        assert rg.name == "Team Drive"
        assert rg.external_group_id == "d1"

    @pytest.mark.asyncio
    async def test_bad_created_time(self, connector):
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        drive = {"id": "d1", "name": "Drive", "createdTime": "invalid-date"}
        await connector._create_and_sync_shared_drive_record_group(drive)
        connector.data_entities_processor.on_new_record_groups.assert_awaited_once()


class TestSyncRecordGroups:
    @pytest.mark.asyncio
    async def test_no_drive_source(self, connector):
        connector.drive_data_source = None
        with pytest.raises(ValueError, match="Drive data source not initialized"):
            await connector._sync_record_groups()

    @pytest.mark.asyncio
    async def test_sync_shared_and_personal(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={
            "drives": [{"id": "d1", "name": "Shared"}]
        })
        connector._create_and_sync_shared_drive_record_group = AsyncMock()
        connector._create_personal_record_group = AsyncMock()
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        connector.synced_users = [user]
        result = await connector._sync_record_groups()
        assert len(result) == 1
        connector._create_and_sync_shared_drive_record_group.assert_awaited_once()
        connector._create_personal_record_group.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_continues_on_shared_drive_error(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={
            "drives": [{"id": "d1", "name": "Bad"}, {"id": "d2", "name": "Good"}]
        })
        connector._create_and_sync_shared_drive_record_group = AsyncMock(
            side_effect=[RuntimeError("fail"), None]
        )
        connector._create_personal_record_group = AsyncMock()
        connector.synced_users = []
        result = await connector._sync_record_groups()
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_pagination(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(side_effect=[
            {"drives": [{"id": "d1", "name": "D1"}], "nextPageToken": "t"},
            {"drives": [{"id": "d2", "name": "D2"}]},
        ])
        connector._create_and_sync_shared_drive_record_group = AsyncMock()
        connector._create_personal_record_group = AsyncMock()
        connector.synced_users = []
        result = await connector._sync_record_groups()
        assert len(result) == 2


class TestCreatePersonalRecordGroup:
    @pytest.mark.asyncio
    async def test_creates_my_drive_and_shared_with_me(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = AsyncMock()
            mock_client.get_client.return_value = MagicMock()
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            from app.sources.external.google.drive.drive import GoogleDriveDataSource
            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource"
            ) as MockDDS:
                mock_dds = AsyncMock()
                mock_dds.files_get = AsyncMock(return_value={"id": "root-id"})
                MockDDS.return_value = mock_dds

                user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                               email="u@t.com", full_name="User One", is_active=True)
                await connector._create_personal_record_group(user)
                connector.data_entities_processor.on_new_record_groups.assert_awaited_once()
                args = connector.data_entities_processor.on_new_record_groups.call_args[0][0]
                assert len(args) == 2
                assert "My Drive" in args[0][0].description or "Drive" in args[0][0].name
                assert "Shared with Me" in args[1][0].description
                assert connector._my_drive_root_ids == {"root-id"}, "the sweep skips this root for every other user"

    @pytest.mark.asyncio
    async def test_raises_if_no_drive_id(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = AsyncMock()
            mock_client.get_client.return_value = MagicMock()
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource"
            ) as MockDDS:
                mock_dds = AsyncMock()
                mock_dds.files_get = AsyncMock(return_value={})
                MockDDS.return_value = mock_dds

                user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                               email="u@t.com", full_name="User One", is_active=True)
                with pytest.raises(Exception):
                    await connector._create_personal_record_group(user)


class TestParseDatetime:
    def test_string_date(self, connector):
        result = connector._parse_datetime("2025-01-15T00:00:00Z")
        assert result is not None
        assert isinstance(result, int)

    def test_none_returns_none(self, connector):
        assert connector._parse_datetime(None) is None

    def test_invalid_string(self, connector):
        assert connector._parse_datetime("not-a-date") is None

    def test_datetime_object(self, connector):
        dt = datetime(2025, 1, 15, tzinfo=timezone.utc)
        result = connector._parse_datetime(dt)
        assert result is not None


class TestPassDateFilters:
    def test_no_filters_passes(self, connector):
        meta = _make_file_metadata()
        assert connector._pass_date_filters(meta) is True

    def test_folder_always_passes(self, connector):
        meta = _make_file_metadata(mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value)
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso.return_value = ("2030-01-01T00:00:00Z", None)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(return_value=mock_filter)
        assert connector._pass_date_filters(meta) is True

    def test_created_before_start_fails(self, connector):
        meta = _make_file_metadata(created_time="2020-01-01T00:00:00Z")
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso.return_value = ("2024-01-01T00:00:00Z", None)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: mock_filter if k == SyncFilterKey.CREATED else None)
        assert connector._pass_date_filters(meta) is False

    def test_created_after_end_fails(self, connector):
        meta = _make_file_metadata(created_time="2026-01-01T00:00:00Z")
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso.return_value = (None, "2025-01-01T00:00:00Z")
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: mock_filter if k == SyncFilterKey.CREATED else None)
        assert connector._pass_date_filters(meta) is False

    def test_modified_before_start_fails(self, connector):
        meta = _make_file_metadata(modified_time="2020-01-01T00:00:00Z")
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso.return_value = ("2024-01-01T00:00:00Z", None)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: mock_filter if k == SyncFilterKey.MODIFIED else None)
        assert connector._pass_date_filters(meta) is False


class TestPassExtensionFilter:
    def test_no_filter_passes(self, connector):
        meta = _make_file_metadata()
        assert connector._pass_extension_filter(meta) is True

    def test_folder_always_passes(self, connector):
        meta = _make_file_metadata(mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value)
        assert connector._pass_extension_filter(meta) is True

    def test_in_filter_allows_matching(self, connector):
        meta = _make_file_metadata(file_extension="pdf")
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf", "docx"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is True

    def test_in_filter_rejects_non_matching(self, connector):
        meta = _make_file_metadata(file_extension="zip")
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf", "docx"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is False

    def test_not_in_filter_allows_non_matching(self, connector):
        meta = _make_file_metadata(file_extension="zip")
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf", "docx"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.NOT_IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is True

    def test_google_doc_mime_type_in_filter(self, connector):
        meta = _make_file_metadata(mime_type=MimeTypes.GOOGLE_DOCS.value, file_extension=None)
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = [MimeTypes.GOOGLE_DOCS.value]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is True

    def test_no_extension_in_filter_fails(self, connector):
        meta = {"id": "f1", "name": "noext", "mimeType": "text/plain"}
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is False

    def test_no_extension_not_in_filter_passes(self, connector):
        meta = {"id": "f1", "name": "noext", "mimeType": "text/plain"}
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.NOT_IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is True

    def test_extension_from_name(self, connector):
        meta = {"id": "f1", "name": "file.docx", "mimeType": "application/doc"}
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["docx"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is True


class TestProcessDriveItem:
    @pytest.mark.asyncio
    async def test_skip_no_id(self, connector):
        result = await connector._process_drive_item({}, "uid", "u@t.com", "d1")
        assert result is None

    @pytest.mark.asyncio
    async def test_new_file(self, connector):
        meta = _make_file_metadata(parents=["parent-1"])
        connector._fetch_permissions = AsyncMock(return_value=([
            Permission(email="u@t.com", type=PermissionType.READ, entity_type=EntityType.USER)
        ], False, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result is not None
        assert result.is_new is True
        assert result.record.record_name == "test.txt"

    @pytest.mark.asyncio
    async def test_existing_file_no_change(self, connector):
        existing = _make_record(record_name="test.txt", external_revision_id="rev-1", parent_external_record_id="parent-1")
        existing.indexing_status = "indexed"
        existing.extraction_status = "done"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing
        )
        meta = _make_file_metadata(parents=["parent-1"])
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result is not None
        assert result.is_new is False

    @pytest.mark.asyncio
    async def test_existing_file_content_changed(self, connector):
        existing = _make_record(record_name="test.txt", external_revision_id="rev-old")
        existing.indexing_status = "indexed"
        existing.extraction_status = "done"
        existing.parent_external_record_id = "parent-1"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing
        )
        meta = _make_file_metadata(parents=["parent-1"])
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result.is_updated is True
        assert result.content_changed is True

    @pytest.mark.asyncio
    async def test_existing_file_name_changed(self, connector):
        existing = _make_record(record_name="old_name.txt", external_revision_id="rev-1")
        existing.indexing_status = "indexed"
        existing.extraction_status = "done"
        existing.parent_external_record_id = "parent-1"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing
        )
        meta = _make_file_metadata(parents=["parent-1"])
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result.metadata_changed is True

    @pytest.mark.asyncio
    async def test_shared_with_me_detection(self, connector):
        meta = _make_file_metadata(shared=True, owners=[{"emailAddress": "other@t.com"}])
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result.record.shared_with_me_record_group_ids == ["0S:u@t.com"]

    @pytest.mark.asyncio
    async def test_date_filter_skip(self, connector):
        connector._pass_date_filters = MagicMock(return_value=False)
        meta = _make_file_metadata()
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result is None

    @pytest.mark.asyncio
    async def test_extension_filter_skip(self, connector):
        connector._pass_extension_filter = MagicMock(return_value=False)
        meta = _make_file_metadata()
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result is None

    @pytest.mark.asyncio
    async def test_fallback_permissions(self, connector):
        existing = _make_record()
        existing.parent_external_record_id = "parent-1"
        existing.indexing_status = "indexed"
        existing.extraction_status = "done"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing
        )
        meta = _make_file_metadata(parents=["parent-1"])
        connector._fetch_permissions = AsyncMock(return_value=([
            Permission(email="u@t.com", type=PermissionType.READ, entity_type=EntityType.USER)
        ], True, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        connector.data_entities_processor.add_permission_to_record.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_error_returns_none(self, connector):
        meta = _make_file_metadata()
        connector._pass_date_filters = MagicMock(side_effect=Exception("boom"))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result is None


class TestProcessDriveItemsGenerator:
    @pytest.mark.asyncio
    async def test_yields_records(self, connector):
        meta = _make_file_metadata()
        update = RecordUpdate(
            record=MagicMock(is_shared=False, shared_with_me_record_group_ids=[]),
            is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            new_permissions=[]
        )
        connector._process_drive_item = AsyncMock(return_value=update)
        results = []
        async for item in connector._process_drive_items_generator([meta], "uid", "u@t.com", "d1"):
            results.append(item)
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_skips_none_results(self, connector):
        connector._process_drive_item = AsyncMock(return_value=None)
        results = []
        async for item in connector._process_drive_items_generator([{}], "uid", "u@t.com", "d1"):
            results.append(item)
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_auto_index_off_shared(self, connector):
        record = MagicMock(is_shared=True, shared_with_me_record_group_ids=[])
        update = RecordUpdate(
            record=record, is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            new_permissions=[]
        )
        connector._process_drive_item = AsyncMock(return_value=update)
        mock_filter = MagicMock()
        mock_filter.is_enabled = MagicMock(return_value=False)
        connector.indexing_filters = mock_filter
        results = []
        async for item in connector._process_drive_items_generator([_make_file_metadata()], "uid", "u@t.com", "d1"):
            results.append(item)
        assert record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestHandleRecordUpdates:
    @pytest.mark.asyncio
    async def test_deleted(self, connector):
        existing = MagicMock()
        existing.id = "rec-f1"
        existing.record_name = "f1"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing
        )
        update = RecordUpdate(
            record=None, is_new=False, is_updated=False, is_deleted=True,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            external_record_id="f1"
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_deleted.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_metadata_changed(self, connector):
        record = MagicMock()
        record.record_name = "test"
        update = RecordUpdate(
            record=record, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=True, content_changed=False, permissions_changed=False
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_metadata_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_content_changed(self, connector):
        record = MagicMock()
        record.record_name = "test"
        update = RecordUpdate(
            record=record, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=False, content_changed=True, permissions_changed=False
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_content_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_permissions_changed(self, connector):
        record = MagicMock()
        record.record_name = "test"
        update = RecordUpdate(
            record=record, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=True,
            new_permissions=[Permission(email="u@t.com", type=PermissionType.READ, entity_type=EntityType.USER)]
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_updated_record_permissions.assert_awaited_once()


class TestProcessDriveFilesBatch:
    @pytest.mark.asyncio
    async def test_processes_files(self, connector):
        record = MagicMock()
        perms = []
        update = RecordUpdate(
            record=record, is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            new_permissions=perms
        )

        async def gen(*a, **kw):
            yield (record, perms, update)

        connector._process_drive_items_generator = gen
        batch_records, batch_count, total = await connector._process_drive_files_batch(
            files=[{}], user_id="uid", user_email="u@t.com", drive_id="d1",
            is_shared_drive=False, context_name="test", batch_records=[], batch_count=0, total_counter=0
        )
        assert len(batch_records) == 1
        assert total == 1

    @pytest.mark.asyncio
    async def test_handles_deleted_records(self, connector):
        update = RecordUpdate(
            record=None, is_new=False, is_updated=False, is_deleted=True,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            external_record_id="f1"
        )
        connector._handle_record_updates = AsyncMock()

        async def gen(*a, **kw):
            yield (None, [], update)

        connector._process_drive_items_generator = gen
        batch_records, batch_count, total = await connector._process_drive_files_batch(
            files=[{}], user_id="uid", user_email="u@t.com", drive_id="d1",
            is_shared_drive=False, context_name="test", batch_records=[], batch_count=0, total_counter=0
        )
        connector._handle_record_updates.assert_awaited_once()
        assert len(batch_records) == 0


class TestProcessRemainingBatchRecords:
    @pytest.mark.asyncio
    async def test_processes_remaining(self, connector):
        batch = [("rec", "perms")]
        result, count = await connector._process_remaining_batch_records(batch, "test")
        connector.data_entities_processor.on_new_records.assert_awaited_once()
        assert result == []
        assert count == 0

    @pytest.mark.asyncio
    async def test_empty_batch(self, connector):
        result, count = await connector._process_remaining_batch_records([], "test")
        connector.data_entities_processor.on_new_records.assert_not_awaited()
        assert result == []


class TestHandleDriveError:
    @pytest.mark.asyncio
    async def test_http_403_team_drive_membership_required(self, connector):
        resp = MagicMock()
        resp.status = HttpStatusCode.FORBIDDEN.value
        err = HttpError(resp, b"Forbidden")
        err.error_details = [{"reason": "teamDriveMembershipRequired"}]
        result = await connector._handle_drive_error(err, "Drive", "d1")
        assert result is True

    @pytest.mark.asyncio
    async def test_http_other_error(self, connector):
        resp = MagicMock()
        resp.status = 500
        err = HttpError(resp, b"Error")
        result = await connector._handle_drive_error(err, "Drive", "d1")
        assert result is True

    @pytest.mark.asyncio
    async def test_generic_error(self, connector):
        err = RuntimeError("oops")
        result = await connector._handle_drive_error(err, "Drive", "d1")
        assert result is True


class TestProcessUsersInBatches:
    @pytest.mark.asyncio
    async def test_filters_active_users(self, connector):
        active = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                         email="u1@t.com", full_name="U1", is_active=True)
        inactive = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u2",
                           email="u2@t.com", full_name="U2", is_active=True)
        connector.data_entities_processor.get_all_active_users = AsyncMock(return_value=[active])
        connector._run_sync_with_yield = AsyncMock()
        await connector._process_users_in_batches([active, inactive])
        connector._run_sync_with_yield.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_empty_users(self, connector):
        connector.data_entities_processor.get_all_active_users = AsyncMock(return_value=[])
        connector._run_sync_with_yield = AsyncMock()
        await connector._process_users_in_batches([])
        connector._run_sync_with_yield.assert_not_awaited()


class TestTestConnectionAndAccess:
    @pytest.mark.asyncio
    async def test_returns_true_when_initialized(self, connector):
        result = await connector.test_connection_and_access()
        assert result is True

    @pytest.mark.asyncio
    async def test_returns_false_no_drive_source(self, connector):
        connector.drive_data_source = None
        result = await connector.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_no_admin_source(self, connector):
        connector.admin_data_source = None
        result = await connector.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_no_clients(self, connector):
        connector.drive_client = None
        connector.admin_client = None
        result = await connector.test_connection_and_access()
        assert result is False


class TestGetSignedUrl:
    def test_raises_not_implemented(self, connector):
        with pytest.raises(NotImplementedError):
            connector.get_signed_url(MagicMock())


class TestRunIncrementalSync:
    @pytest.mark.asyncio
    async def test_raises_not_implemented(self, connector):
        with pytest.raises(NotImplementedError):
            await connector.run_incremental_sync()


class TestHandleWebhookNotification:
    def test_raises_not_implemented(self, connector):
        with pytest.raises(NotImplementedError):
            connector.handle_webhook_notification({})


class TestGetFilterOptions:
    @pytest.mark.asyncio
    async def test_routes_drive_ids_to_helper(self, connector):
        connector._get_shared_drive_options = AsyncMock(
            return_value=MagicMock(success=True)
        )
        result = await connector.get_filter_options(SyncFilterKey.DRIVE_IDS, page=1, limit=10)
        connector._get_shared_drive_options.assert_awaited_once_with(1, 10, None, None)
        assert result.success is True

    @pytest.mark.asyncio
    async def test_routes_drive_ids_with_search_and_cursor(self, connector):
        connector._get_shared_drive_options = AsyncMock(
            return_value=MagicMock(success=True)
        )
        await connector.get_filter_options(
            SyncFilterKey.DRIVE_IDS, page=2, limit=5, search="eng", cursor="tok-abc"
        )
        connector._get_shared_drive_options.assert_awaited_once_with(2, 5, "eng", "tok-abc")

    @pytest.mark.asyncio
    async def test_raises_for_unknown_filter_key(self, connector):
        with pytest.raises(ValueError, match="Unsupported filter key"):
            await connector.get_filter_options("unknown_key")


class TestPassDriveIdsFilter:
    def test_no_filter_set_allows_all(self, connector):
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(return_value=None)
        assert connector._pass_drive_ids_filter("drive-1") is True

    def test_empty_filter_allows_all(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = True
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(return_value=mock_filter)
        assert connector._pass_drive_ids_filter("drive-1") is True

    def test_non_list_value_allows_all(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = "not-a-list"
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(return_value=mock_filter)
        assert connector._pass_drive_ids_filter("drive-1") is True

    def test_empty_drive_id_returns_false(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["drive-1", "drive-2"]
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(return_value=mock_filter)
        assert connector._pass_drive_ids_filter("") is False

    def test_in_operator_allows_listed_drive(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["drive-1", "drive-2"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.DRIVE_IDS else None
        )
        assert connector._pass_drive_ids_filter("drive-1") is True

    def test_in_operator_rejects_unlisted_drive(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["drive-1", "drive-2"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.DRIVE_IDS else None
        )
        assert connector._pass_drive_ids_filter("drive-99") is False

    def test_not_in_operator_allows_unlisted_drive(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["drive-1", "drive-2"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.NOT_IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.DRIVE_IDS else None
        )
        assert connector._pass_drive_ids_filter("drive-99") is True

    def test_not_in_operator_rejects_listed_drive(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["drive-1", "drive-2"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.NOT_IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.DRIVE_IDS else None
        )
        assert connector._pass_drive_ids_filter("drive-1") is False

    def test_unknown_operator_allows_drive(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["drive-1"]
        mock_filter.get_operator.return_value = MagicMock(value="unsupported_op")
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(return_value=mock_filter)
        assert connector._pass_drive_ids_filter("drive-1") is True


def _make_http_error(status: int, content: bytes = b"error") -> HttpError:
    mock_resp = MagicMock()
    mock_resp.status = status
    mock_resp.reason = "Error"
    return HttpError(mock_resp, content)


class TestGetSharedDriveOptions:
    @pytest.mark.asyncio
    async def test_success_no_pagination(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={
            "drives": [
                {"id": "drv-1", "name": "Engineering"},
                {"id": "drv-2", "name": "Marketing"},
            ]
        })
        result = await connector._get_shared_drive_options(page=1, limit=20, search=None)
        assert result.success is True
        assert len(result.options) == 2
        assert result.options[0].id == "drv-1"
        assert result.options[0].label == "Engineering"
        assert result.has_more is False
        assert result.cursor is None

    @pytest.mark.asyncio
    async def test_success_with_next_page_token(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={
            "drives": [{"id": "drv-1", "name": "Engineering"}],
            "nextPageToken": "tok-xyz",
        })
        result = await connector._get_shared_drive_options(page=1, limit=1, search=None)
        assert result.success is True
        assert result.has_more is True
        assert result.cursor == "tok-xyz"

    @pytest.mark.asyncio
    async def test_success_with_cursor_forwarded(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={"drives": []})
        await connector._get_shared_drive_options(page=2, limit=5, search=None, cursor="prev-tok")
        connector.drive_data_source.drives_list.assert_awaited_once_with(
            pageSize=5, pageToken="prev-tok", q=None, useDomainAdminAccess=True
        )

    @pytest.mark.asyncio
    async def test_search_builds_q_param(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={"drives": []})
        await connector._get_shared_drive_options(page=1, limit=20, search="  eng  ")
        connector.drive_data_source.drives_list.assert_awaited_once_with(
            pageSize=20, pageToken=None, q="name contains 'eng'", useDomainAdminAccess=True
        )

    @pytest.mark.asyncio
    async def test_blank_search_sends_no_q(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={"drives": []})
        await connector._get_shared_drive_options(page=1, limit=20, search="   ")
        connector.drive_data_source.drives_list.assert_awaited_once_with(
            pageSize=20, pageToken=None, q=None, useDomainAdminAccess=True
        )

    @pytest.mark.asyncio
    async def test_drives_without_id_are_skipped(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={
            "drives": [
                {"id": "drv-1", "name": "Good"},
                {"name": "No ID drive"},
                {"id": "", "name": "Empty ID"},
            ]
        })
        result = await connector._get_shared_drive_options(page=1, limit=20, search=None)
        assert result.success is True
        assert len(result.options) == 1
        assert result.options[0].id == "drv-1"

    @pytest.mark.asyncio
    async def test_drive_without_name_uses_id_as_label(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={
            "drives": [{"id": "drv-no-name"}]
        })
        result = await connector._get_shared_drive_options(page=1, limit=20, search=None)
        assert result.success is True
        assert result.options[0].label == "drv-no-name"

    @pytest.mark.asyncio
    async def test_http_error_is_logged_and_reraised(self, connector, caplog):
        http_error = _make_http_error(HttpStatusCode.FORBIDDEN.value)
        connector.drive_data_source.drives_list = AsyncMock(side_effect=http_error)

        with caplog.at_level(logging.ERROR):
            with pytest.raises(HttpError):
                await connector._get_shared_drive_options(page=1, limit=20, search=None)

        assert "HTTP error returned status 403" in caplog.text

    @pytest.mark.asyncio
    async def test_httplib2_error_is_logged_and_reraised(self, connector, caplog):
        transport_error = HttpLib2Error("connection failed")
        connector.drive_data_source.drives_list = AsyncMock(side_effect=transport_error)

        with caplog.at_level(logging.ERROR):
            with pytest.raises(HttpLib2Error):
                await connector._get_shared_drive_options(page=1, limit=20, search=None)

        assert "httplib2 error while fetching shared drive filter options" in caplog.text

    @pytest.mark.asyncio
    async def test_unexpected_error_propagates(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(
            side_effect=RuntimeError("API quota exceeded")
        )

        with pytest.raises(RuntimeError, match="API quota exceeded"):
            await connector._get_shared_drive_options(page=1, limit=20, search=None)

    @pytest.mark.asyncio
    async def test_empty_drives_list(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={"drives": []})
        result = await connector._get_shared_drive_options(page=1, limit=20, search=None)
        assert result.success is True
        assert result.options == []
        assert result.has_more is False

    @pytest.mark.asyncio
    async def test_missing_drives_key_in_response(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={})
        result = await connector._get_shared_drive_options(page=1, limit=20, search=None)
        assert result.success is True
        assert result.options == []

    @pytest.mark.asyncio
    async def test_uninitialized_drive_source_returns_failure(self, connector):
        connector.drive_data_source = None
        result = await connector._get_shared_drive_options(page=1, limit=20, search=None)
        assert result.success is False
        assert "not initialized" in result.message

    @pytest.mark.asyncio
    async def test_search_with_single_quote_is_escaped(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={"drives": []})
        await connector._get_shared_drive_options(page=1, limit=20, search="User's Drive")
        connector.drive_data_source.drives_list.assert_awaited_once_with(
            pageSize=20, pageToken=None,
            q="name contains 'User\\'s Drive'",
            useDomainAdminAccess=True,
        )


class TestReindexRecords:
    @pytest.mark.asyncio
    async def test_empty_records(self, connector):
        await connector.reindex_records([])

    @pytest.mark.asyncio
    async def test_no_drive_source(self, connector):
        connector.drive_data_source = None
        with pytest.raises(Exception, match="Drive data source not initialized"):
            await connector.reindex_records([_make_record()])

    @pytest.mark.asyncio
    async def test_reindex_with_updated_records(self, connector):
        record = _make_record()
        updated_file = MagicMock()
        updated_file.id = "rec-1"
        connector._check_and_fetch_updated_record = AsyncMock(
            return_value=(updated_file, [])
        )
        await connector.reindex_records([record])
        connector.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reindex_non_updated_records(self, connector):
        record = _make_record()
        connector._check_and_fetch_updated_record = AsyncMock(return_value=None)
        await connector.reindex_records([record])
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reindex_continues_on_check_error(self, connector):
        r1 = _make_record(record_id="r1")
        r2 = _make_record(record_id="r2")
        connector._check_and_fetch_updated_record = AsyncMock(
            side_effect=[RuntimeError("fail"), None]
        )
        await connector.reindex_records([r1, r2])
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once()


class TestCheckAndFetchUpdatedRecord:
    @pytest.mark.asyncio
    async def test_missing_file_id(self, connector):
        record = _make_record(external_id=None)
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_no_user_with_permission(self, connector):
        record = _make_record()
        provider = _make_mock_data_store_provider(user_with_perm=None)
        connector.data_store_provider = provider
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_user_without_email(self, connector):
        user_perm = MagicMock()
        user_perm.email = None
        user_perm.source_user_id = None
        provider = _make_mock_data_store_provider(user_with_perm=user_perm)
        connector.data_store_provider = provider
        record = _make_record()
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None


class TestCleanup:
    @pytest.mark.asyncio
    async def test_cleanup_clears_resources(self, connector):
        await connector.cleanup()
        assert connector.drive_data_source is None
        assert connector.admin_data_source is None
        assert connector.drive_client is None
        assert connector.admin_client is None
        assert connector.config is None


class TestStreamRecord:
    @pytest.mark.asyncio
    async def test_no_file_id_raises(self, connector):
        record = MagicMock(spec=Record)
        record.external_record_id = None
        record.record_name = "test"
        record.record_type = RecordType.FILE
        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(record)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    @pytest.mark.asyncio
    async def test_stream_regular_file(self, connector):
        record = MagicMock(spec=Record)
        record.external_record_id = "file-1"
        record.record_name = "test.pdf"
        record.id = "rec-1"

        user_mock = {"email": "u@t.com"}
        provider = _make_mock_data_store_provider(user_by_id=user_mock)
        connector.data_store_provider = provider

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_get = MagicMock()
        mock_get.execute.return_value = {"id": "file-1", "name": "test.pdf", "mimeType": "application/pdf"}
        mock_files.get.return_value = mock_get
        mock_get_media = MagicMock()
        mock_files.get_media.return_value = mock_get_media
        mock_service.files.return_value = mock_files
        connector._get_drive_service_for_user = AsyncMock(return_value=mock_service)
        connector._get_file_metadata_from_drive = AsyncMock(return_value={
            "mimeType": "application/pdf"
        })

        with patch(
            "app.connectors.sources.google.drive.team.connector.create_stream_record_response"
        ) as mock_stream:
            mock_stream.return_value = MagicMock()
            result = await connector.stream_record(record, user_id="user-1")
            mock_stream.assert_called_once()

    @pytest.mark.asyncio
    async def test_stream_google_workspace_export(self, connector):
        record = MagicMock(spec=Record)
        record.external_record_id = "file-1"
        record.record_name = "doc"
        record.id = "rec-1"

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_export = MagicMock()
        mock_files.export_media.return_value = mock_export
        mock_service.files.return_value = mock_files

        connector._get_drive_service_for_user = AsyncMock(return_value=mock_service)
        connector._get_file_metadata_from_drive = AsyncMock(return_value={
            "mimeType": "application/vnd.google-apps.document"
        })

        user_perm = MagicMock()
        user_perm.email = "u@t.com"
        provider = _make_mock_data_store_provider(user_with_perm=user_perm)
        connector.data_store_provider = provider

        with patch(
            "app.connectors.sources.google.drive.team.connector.create_stream_record_response"
        ) as mock_stream:
            mock_stream.return_value = MagicMock()
            result = await connector.stream_record(record)
            mock_stream.assert_called_once()

    @pytest.mark.asyncio
    async def test_stream_google_workspace_to_pdf(self, connector):
        record = MagicMock(spec=Record)
        record.external_record_id = "file-1"
        record.record_name = "doc"
        record.id = "rec-1"

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_export = MagicMock()
        mock_files.export_media.return_value = mock_export
        mock_service.files.return_value = mock_files

        connector._get_drive_service_for_user = AsyncMock(return_value=mock_service)
        connector._get_file_metadata_from_drive = AsyncMock(return_value={
            "mimeType": "application/vnd.google-apps.spreadsheet"
        })

        user_perm = MagicMock()
        user_perm.email = "u@t.com"
        provider = _make_mock_data_store_provider(user_with_perm=user_perm)
        connector.data_store_provider = provider

        with patch(
            "app.connectors.sources.google.drive.team.connector.create_stream_record_response"
        ) as mock_stream:
            mock_stream.return_value = MagicMock()
            result = await connector.stream_record(record, convertTo=MimeTypes.PDF.value)
            mock_stream.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("file_name", ["file.docx", "../../file.docx", "/etc/file.docx"])
    async def test_stream_regular_file_to_pdf_writes_inside_temp_dir(self, connector, file_name):
        record = MagicMock(spec=Record)
        record.external_record_id = "file-1"
        record.record_name = file_name
        record.id = "rec-1"

        mock_service = MagicMock()
        connector._get_drive_service_for_user = AsyncMock(return_value=mock_service)
        connector._get_file_metadata_from_drive = AsyncMock(return_value={
            "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        })
        connector._convert_to_pdf = AsyncMock(return_value="/tmp/test_dir/file.pdf")

        user_perm = MagicMock()
        user_perm.email = "u@t.com"
        connector.data_store_provider = _make_mock_data_store_provider(user_with_perm=user_perm)

        status = MagicMock()
        status.progress.return_value = 1.0
        with patch(
            "app.connectors.sources.google.drive.team.connector.MediaIoBaseDownload"
        ) as mock_download, patch(
            "app.connectors.sources.google.drive.team.connector.create_stream_record_response"
        ) as mock_stream, patch("builtins.open", MagicMock()), patch(
            "tempfile.mkdtemp", return_value="/tmp/test_dir"
        ):
            mock_download.return_value.next_chunk.return_value = (status, True)
            mock_stream.return_value = MagicMock()

            await connector.stream_record(record, convertTo=MimeTypes.PDF.value)

            path, temp_dir = connector._convert_to_pdf.await_args.args
            assert temp_dir == "/tmp/test_dir"
            assert os.path.dirname(path) == temp_dir


class TestGetDriveServiceForUser:
    @pytest.mark.asyncio
    async def test_with_user_email(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = AsyncMock()
            mock_client.get_client.return_value = MagicMock()
            MockGC.build_from_services = AsyncMock(return_value=mock_client)
            result = await connector._get_drive_service_for_user("u@t.com")
            assert result is not None

    @pytest.mark.asyncio
    async def test_without_user_email(self, connector):
        connector.drive_client = MagicMock()
        connector.drive_client.get_client.return_value = MagicMock()
        result = await connector._get_drive_service_for_user()
        assert result is not None

    @pytest.mark.asyncio
    async def test_no_client_raises(self, connector):
        connector.drive_client = None
        with pytest.raises(HTTPException):
            await connector._get_drive_service_for_user()

    @pytest.mark.asyncio
    async def test_impersonation_failure_raises(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            MockGC.build_from_services = AsyncMock(side_effect=RuntimeError("fail"))
            connector.drive_client = MagicMock()
            connector.drive_client.get_client.return_value = MagicMock()
            with pytest.raises(RuntimeError, match="fail"):
                await connector._get_drive_service_for_user("u@t.com")


class TestGetFileMetadataFromDrive:
    @pytest.mark.asyncio
    async def test_success(self, connector):
        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_get = MagicMock()
        mock_get.execute.return_value = {"id": "f1", "name": "test", "mimeType": "text/plain"}
        mock_files.get.return_value = mock_get
        mock_service.files.return_value = mock_files
        result = await connector._get_file_metadata_from_drive("f1", mock_service)
        assert result["id"] == "f1"

    @pytest.mark.asyncio
    async def test_not_found(self, connector):
        mock_service = MagicMock()
        mock_files = MagicMock()
        resp = MagicMock()
        resp.status = HttpStatusCode.NOT_FOUND.value
        mock_files.get.return_value.execute.side_effect = HttpError(resp, b"Not Found")
        mock_service.files.return_value = mock_files
        with pytest.raises(HTTPException) as exc_info:
            await connector._get_file_metadata_from_drive("f1", mock_service)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    @pytest.mark.asyncio
    async def test_other_http_error(self, connector):
        mock_service = MagicMock()
        mock_files = MagicMock()
        resp = MagicMock()
        resp.status = 500
        mock_files.get.return_value.execute.side_effect = HttpError(resp, b"Error")
        mock_service.files.return_value = mock_files
        with pytest.raises(HTTPException):
            await connector._get_file_metadata_from_drive("f1", mock_service)


class TestStreamGoogleApiRequest:
    @pytest.mark.asyncio
    async def test_stream_chunks(self, connector):
        mock_request = MagicMock()
        with patch(
            "app.connectors.sources.google.drive.team.connector.MediaIoBaseDownload"
        ) as MockDownloader:
            mock_dl = MagicMock()
            mock_dl.next_chunk.side_effect = [
                (MagicMock(), False),
                (MagicMock(), True),
            ]
            MockDownloader.return_value = mock_dl
            chunks = []
            async for chunk in connector._stream_google_api_request(mock_request):
                if chunk:
                    chunks.append(chunk)


class TestSyncPersonalDrive:
    @pytest.mark.asyncio
    async def test_full_sync(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        user_dds = AsyncMock()
        user_dds.about_get = AsyncMock(return_value={"user": {"permissionId": "p1", "emailAddress": "u@t.com"}})
        user_dds.files_get = AsyncMock(return_value={"id": "root-1"})
        user_dds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": "tok123"})
        user_dds.files_list = AsyncMock(return_value={"files": []})

        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.drive_delta_sync_point.update_sync_point = AsyncMock()

        connector._process_drive_files_batch = AsyncMock(return_value=([], 0, 0))
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))

        await connector.sync_personal_drive(user, user_dds, "p1", "root-1")
        connector.drive_delta_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_incremental_sync(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        user_dds = AsyncMock()
        user_dds.changes_list = AsyncMock(return_value={
            "changes": [],
            "newStartPageToken": "new-tok"
        })

        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "old-tok-123456789012345"}
        )
        connector.drive_delta_sync_point.update_sync_point = AsyncMock()

        connector._process_drive_files_batch = AsyncMock(return_value=([], 0, 0))
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))

        await connector.sync_personal_drive(user, user_dds, "p1", "root-1")
        connector.drive_delta_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_full_sync_leaves_shared_drive_items_to_their_drive(self, connector):
        """A shared drive item in the personal listing must not be filed under My Drive."""
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        user_dds = AsyncMock()
        user_dds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": "tok123"})
        user_dds.files_list = AsyncMock(return_value={"files": [
            {"id": "my-file", "name": "mine.txt"},
            {"id": "sd-folder", "name": "common", "driveId": "sd-1", "parents": ["sd-1"]},
        ]})

        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.drive_delta_sync_point.update_sync_point = AsyncMock()

        connector._process_drive_files_batch = AsyncMock(return_value=([], 0, 0))
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))
        connector._delete_trashed_records = AsyncMock()
        connector.sync_shared_with_me = AsyncMock()

        await connector.sync_personal_drive(user, user_dds, "p1", "root-1")

        connector._process_drive_files_batch.assert_awaited_once()
        kwargs = connector._process_drive_files_batch.await_args.kwargs
        assert kwargs["drive_id"] == "root-1"
        assert [f["id"] for f in kwargs["files"]] == ["my-file"]


class TestSyncSharedDrives:
    @pytest.mark.asyncio
    async def test_no_shared_drives(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        user_dds = AsyncMock()
        user_dds.drives_list = AsyncMock(return_value={"drives": []})
        await connector.sync_shared_drives(user, user_dds, "p1")

    @pytest.mark.asyncio
    async def test_with_shared_drives_full_sync(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        user_dds = AsyncMock()
        user_dds.drives_list = AsyncMock(return_value={
            "drives": [{"id": "sd1", "name": "Shared"}]
        })
        user_dds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": "tok"})
        user_dds.files_list = AsyncMock(return_value={"files": []})

        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.drive_delta_sync_point.update_sync_point = AsyncMock()

        connector._process_drive_files_batch = AsyncMock(return_value=([], 0, 0))
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))

        await connector.sync_shared_drives(user, user_dds, "p1")
        connector.drive_delta_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_team_drive_membership_required_skip(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        user_dds = AsyncMock()
        user_dds.drives_list = AsyncMock(return_value={
            "drives": [{"id": "sd1", "name": "NoAccess"}]
        })

        err = RuntimeError("nope")
        err.error_details = [{"reason": "teamDriveMembershipRequired"}]

        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(side_effect=err)

        await connector.sync_shared_drives(user, user_dds, "p1")


class TestRunSyncWithYield:
    @pytest.mark.asyncio
    async def test_calls_personal_and_shared(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = AsyncMock()
            mock_client.get_client.return_value = MagicMock()
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource"
            ) as MockDDS:
                mock_dds = AsyncMock()
                mock_dds.about_get = AsyncMock(return_value={
                    "user": {"permissionId": "p1", "emailAddress": "u@t.com"}
                })
                mock_dds.files_get = AsyncMock(return_value={"id": "root-1"})
                mock_dds.drives_list = AsyncMock(return_value={"drives": []})
                MockDDS.return_value = mock_dds

                connector.sync_personal_drive = AsyncMock()
                connector.sync_shared_drives = AsyncMock()
                await connector._run_sync_with_yield(user)
                connector.sync_personal_drive.assert_awaited_once()
                connector.sync_shared_drives.assert_awaited_once()

# =============================================================================
# Merged from test_google_drive_team_full_coverage.py
# =============================================================================

def _make_logger():
    log = logging.getLogger("test_drive_team_fc")
    log.setLevel(logging.DEBUG)
    return log


def _make_mock_tx_store(existing_record=None, user_with_perm=None, user_by_id=None):
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=existing_record)
    tx.create_record_relation = AsyncMock()
    tx.get_first_user_with_permission_to_node = AsyncMock(return_value=user_with_perm)
    tx.get_user_by_user_id = AsyncMock(return_value=user_by_id)
    return tx


def _make_mock_data_store_provider(existing_record=None, user_with_perm=None, user_by_id=None):
    tx = _make_mock_tx_store(existing_record, user_with_perm, user_by_id)
    provider = MagicMock()

    @asynccontextmanager
    async def _transaction():
        yield tx

    provider.transaction = _transaction
    provider._tx_store = tx
    return provider


def _make_google_user(email="user@example.com", user_id="guser-1", full_name="Test User",
                      suspended=False, creation_time="2024-01-01T00:00:00.000Z",
                      organizations=None, given_name="Test", family_name="User"):
    return {
        "id": user_id,
        "primaryEmail": email,
        "name": {"fullName": full_name, "givenName": given_name, "familyName": family_name},
        "suspended": suspended,
        "creationTime": creation_time,
        "organizations": organizations if organizations is not None else [{"title": "Engineer"}],
    }


def _make_file_metadata(
    file_id="file-1", name="test.txt", mime_type="text/plain",
    created_time="2025-01-01T00:00:00Z", modified_time="2025-01-15T00:00:00Z",
    parents=None, shared=False, head_revision_id="rev-1", file_extension="txt",
    size=1024, owners=None, version=None,
):
    meta = {
        "id": file_id, "name": name, "mimeType": mime_type,
        "createdTime": created_time, "modifiedTime": modified_time,
        "shared": shared, "headRevisionId": head_revision_id,
        "fileExtension": file_extension, "size": size,
        "webViewLink": f"https://drive.google.com/file/d/{file_id}/view",
    }
    if parents is not None:
        meta["parents"] = parents
    if owners is not None:
        meta["owners"] = owners
    if version is not None:
        meta["version"] = version
    return meta


def _make_record(record_id="rec-1", external_id="file-1", record_name="test.txt",
                 external_record_group_id="drive-1", version=0,
                 external_revision_id="rev-1", parent_external_record_id=None,
                 indexing_status=None, extraction_status=None):
    r = MagicMock(spec=Record)
    r.id = record_id
    r.external_record_id = external_id
    r.record_name = record_name
    r.external_record_group_id = external_record_group_id
    r.version = version
    r.external_revision_id = external_revision_id
    r.parent_external_record_id = parent_external_record_id
    r.is_placeholder = False
    r.parsing_status = None
    r.indexing_status = indexing_status
    r.extraction_status = extraction_status
    r.record_type = RecordType.FILE
    r.connector_id = "drive-fc-1"
    r.mime_type = "text/plain"
    return r


@pytest.fixture
def connector():
    with patch(
        "app.connectors.sources.google.drive.team.connector.GoogleClient"
    ), patch(
        "app.connectors.sources.google.drive.team.connector.SyncPoint"
    ) as MockSyncPoint:
        mock_sync_point = AsyncMock()
        mock_sync_point.read_sync_point = AsyncMock(return_value=None)
        mock_sync_point.update_sync_point = AsyncMock()
        MockSyncPoint.return_value = mock_sync_point

        from app.connectors.sources.google.drive.team.connector import (
            GoogleDriveTeamConnector,
        )

        logger = _make_logger()
        dep = AsyncMock()
        dep.org_id = "org-1"
        dep.on_new_app_users = AsyncMock()
        dep.on_new_record_groups = AsyncMock()
        dep.skips_permission_writes = AsyncMock(return_value=False)
        dep.on_new_records = AsyncMock()
        dep.on_record_deleted = AsyncMock()
        dep.on_record_metadata_update = AsyncMock()
        dep.on_record_content_update = AsyncMock()
        dep.on_updated_record_permissions = AsyncMock()
        dep.add_permission_to_record = AsyncMock()
        dep.get_all_active_users = AsyncMock(return_value=[])
        dep.reindex_existing_records = AsyncMock()
        dep.get_record_by_external_id = AsyncMock(return_value=None)
        provider = _make_mock_data_store_provider()

        config_svc = AsyncMock()
        config_svc.get_config = AsyncMock(return_value={
            "auth": {
                "adminEmail": "admin@example.com",
                "type": "service_account",
            }
        })

        c = GoogleDriveTeamConnector(
            logger=logger,
            data_entities_processor=dep,
            data_store_provider=provider,
            config_service=config_svc,
            connector_id="drive-fc-1",
            scope="personal",
            created_by="test-user-id",
        )
        stub_source_accounts(c)
        c.admin_data_source = AsyncMock()
        c.drive_data_source = AsyncMock()
        async def execute(operation):
            return operation()
        c.drive_data_source.execute = AsyncMock(side_effect=execute)
        c.admin_client = MagicMock()
        c.drive_client = MagicMock()
        c.sync_filters = FilterCollection()
        c.indexing_filters = FilterCollection()
        # Collaborators the run safety fixes call: account status, groups, access withdrawal.
        c._user_status = MagicMock(compare=AsyncMock(return_value=UserStatusChange()), save=AsyncMock(), forget_fingerprint=AsyncMock())
        dep.get_all_user_groups = AsyncMock(return_value=[])
        dep.remove_user_access_to_connector = AsyncMock(return_value=0)
        dep.on_new_user_groups = AsyncMock()
        c._shared_drives_listed = True  # as after a run's listing; tests set the drives listed
        yield c


class TestInitFullCoverage:
    @pytest.mark.asyncio
    async def test_init_no_config(self, connector):
        connector.config_service.get_config = AsyncMock(return_value=None)
        result = await connector.init()
        assert result is False

    @pytest.mark.asyncio
    async def test_init_no_auth(self, connector):
        connector.config_service.get_config = AsyncMock(return_value={"auth": {}})
        with pytest.raises(ValueError, match="Service account credentials not found"):
            await connector.init()

    @pytest.mark.asyncio
    async def test_init_no_admin_email(self, connector):
        connector.config_service.get_config = AsyncMock(return_value={
            "auth": {"type": "service_account"}
        })
        with pytest.raises(ValueError, match="Admin email not found"):
            await connector.init()


class TestRunSyncFullCoverage:
    @pytest.mark.asyncio
    async def test_run_sync_orchestrates(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(FilterCollection(), FilterCollection()),
        ):
            connector._sync_users = AsyncMock()
            connector._sync_user_groups = AsyncMock()
            connector._sync_record_groups = AsyncMock(return_value=[])
            connector._process_users_in_batches = AsyncMock()
            connector.synced_users = []
            await connector.run_sync()
            connector._sync_users.assert_awaited_once()
            connector._sync_user_groups.assert_awaited_once()
            connector._sync_record_groups.assert_awaited_once()
            connector._process_users_in_batches.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_run_sync_error_propagates(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(FilterCollection(), FilterCollection()),
        ):
            connector._sync_users = AsyncMock(side_effect=RuntimeError("boom"))
            with pytest.raises(RuntimeError, match="boom"):
                await connector.run_sync()


class TestSyncUsersFullCoverage:
    @pytest.mark.asyncio
    async def test_sync_users_no_admin_source(self, connector):
        connector.admin_data_source = None
        with pytest.raises(ValueError, match="Admin data source not initialized"):
            await connector._sync_users()

    @pytest.mark.asyncio
    async def test_sync_users_empty(self, connector):
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": []})
        await connector._sync_users()
        assert connector.synced_users == []

    @pytest.mark.asyncio
    async def test_sync_users_pagination(self, connector):
        page1 = [_make_google_user(email="u1@t.com", user_id="u1")]
        page2 = [_make_google_user(email="u2@t.com", user_id="u2")]
        connector.admin_data_source.users_list = AsyncMock(side_effect=[
            {"users": page1, "nextPageToken": "tok2"},
            {"users": page2},
        ])
        await connector._sync_users()
        assert len(connector.synced_users) == 2
        connector.data_entities_processor.on_new_app_users.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_users_skip_no_email(self, connector):
        no_email_user = {"id": "u1", "name": {"fullName": "No Email"}}
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": [no_email_user]})
        await connector._sync_users()
        assert connector.synced_users == []

    @pytest.mark.asyncio
    async def test_sync_users_suspended(self, connector):
        user = _make_google_user(suspended=True)
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await connector._sync_users()
        assert connector.synced_users[0].is_active is False

    @pytest.mark.asyncio
    async def test_sync_users_name_fallback_given_family(self, connector):
        user = {
            "id": "u1", "primaryEmail": "u@t.com",
            "name": {"givenName": "First", "familyName": "Last"},
            "creationTime": "2024-01-01T00:00:00.000Z",
        }
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await connector._sync_users()
        assert connector.synced_users[0].full_name == "First Last"

    @pytest.mark.asyncio
    async def test_sync_users_name_fallback_email(self, connector):
        user = {
            "id": "u1", "primaryEmail": "u@t.com",
            "name": {},
            "creationTime": "2024-01-01T00:00:00.000Z",
        }
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await connector._sync_users()
        assert connector.synced_users[0].full_name == "u@t.com"

    @pytest.mark.asyncio
    async def test_sync_users_bad_creation_time(self, connector):
        user = _make_google_user()
        user["creationTime"] = "not-a-date"
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await connector._sync_users()
        assert connector.synced_users[0].source_created_at is None

    @pytest.mark.asyncio
    async def test_sync_users_page_error_propagates(self, connector):
        connector.admin_data_source.users_list = AsyncMock(side_effect=RuntimeError("api err"))
        with pytest.raises(RuntimeError, match="api err"):
            await connector._sync_users()


class TestSyncUserGroupsFullCoverage:
    @pytest.mark.asyncio
    async def test_sync_user_groups_no_admin(self, connector):
        connector.admin_data_source = None
        with pytest.raises(ValueError, match="Admin data source not initialized"):
            await connector._sync_user_groups()

    @pytest.mark.asyncio
    async def test_sync_user_groups_empty(self, connector):
        connector.admin_data_source.groups_list = AsyncMock(return_value={"groups": []})
        await connector._sync_user_groups()

    @pytest.mark.asyncio
    async def test_sync_user_groups_with_groups(self, connector):
        connector.admin_data_source.groups_list = AsyncMock(return_value={
            "groups": [{"email": "grp@t.com", "name": "Grp"}]
        })
        connector._process_group = AsyncMock()
        await connector._sync_user_groups()
        connector._process_group.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync_user_groups_continues_on_group_error(self, connector):
        connector.admin_data_source.groups_list = AsyncMock(return_value={
            "groups": [
                {"email": "g1@t.com", "name": "G1"},
                {"email": "g2@t.com", "name": "G2"},
            ]
        })
        connector._process_group = AsyncMock(side_effect=[RuntimeError("fail"), None])
        await connector._sync_user_groups()
        assert connector._process_group.await_count == 2

    @pytest.mark.asyncio
    async def test_sync_user_groups_pagination(self, connector):
        connector.admin_data_source.groups_list = AsyncMock(side_effect=[
            {"groups": [{"email": "g1@t.com", "name": "G1"}], "nextPageToken": "tok"},
            {"groups": [{"email": "g2@t.com", "name": "G2"}]},
        ])
        connector._process_group = AsyncMock()
        await connector._sync_user_groups()
        assert connector._process_group.await_count == 2


class TestProcessGroupFullCoverage:
    @pytest.mark.asyncio
    async def test_process_group_no_email(self, connector):
        await connector._process_group({"name": "No Email Group"})
        connector.data_entities_processor.on_new_user_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_process_group_with_members(self, connector):
        connector._fetch_group_members = AsyncMock(return_value=[
            {"type": "USER", "email": "m1@t.com", "id": "m1"},
        ])
        group = {"email": "grp@t.com", "name": "Grp", "creationTime": "2024-01-01T00:00:00.000Z"}
        await connector._process_group(group)
        connector.data_entities_processor.on_new_user_groups.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_process_group_no_user_members(self, connector):
        connector._fetch_group_members = AsyncMock(return_value=[
            {"type": "GROUP", "email": "sub@t.com", "id": "g1"},
        ])
        group = {"email": "grp@t.com", "name": "Grp"}
        await connector._process_group(group)
        # Stored all the same, with no direct user members.
        connector.data_entities_processor.on_new_user_groups.assert_awaited_once()
        [(_, members)] = connector.data_entities_processor.on_new_user_groups.call_args[0][0]
        assert members == []

    @pytest.mark.asyncio
    async def test_process_group_member_lookup_in_synced_users(self, connector):
        connector.synced_users = [
            AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c1", source_user_id="m1",
                    email="m1@t.com", full_name="Member One", source_created_at=1000, is_active=True)
        ]
        connector._fetch_group_members = AsyncMock(return_value=[
            {"type": "USER", "email": "m1@t.com", "id": "m1"},
        ])
        group = {"email": "grp@t.com", "name": "Grp"}
        await connector._process_group(group)
        args = connector.data_entities_processor.on_new_user_groups.call_args[0][0]
        _, members = args[0]
        assert members[0].full_name == "Member One"

    @pytest.mark.asyncio
    async def test_process_group_name_fallback_email(self, connector):
        connector._fetch_group_members = AsyncMock(return_value=[
            {"type": "USER", "email": "m@t.com", "id": "m1"},
        ])
        group = {"email": "grp@t.com", "name": ""}
        await connector._process_group(group)
        args = connector.data_entities_processor.on_new_user_groups.call_args[0][0]
        user_group, _ = args[0]
        assert user_group.name == "grp@t.com"

    @pytest.mark.asyncio
    async def test_process_group_skip_member_no_email(self, connector):
        connector._fetch_group_members = AsyncMock(return_value=[
            {"type": "USER", "id": "m1"},
        ])
        group = {"email": "grp@t.com", "name": "Grp"}
        await connector._process_group(group)
        # Stored all the same, with no direct user members.
        connector.data_entities_processor.on_new_user_groups.assert_awaited_once()
        [(_, members)] = connector.data_entities_processor.on_new_user_groups.call_args[0][0]
        assert members == []


class TestFetchGroupMembersFullCoverage:
    @pytest.mark.asyncio
    async def test_fetch_group_members_pagination(self, connector):
        connector.admin_data_source.members_list = AsyncMock(side_effect=[
            {"members": [{"id": "m1"}], "nextPageToken": "tok"},
            {"members": [{"id": "m2"}]},
        ])
        result = await connector._fetch_group_members("grp@t.com")
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_fetch_group_members_empty(self, connector):
        connector.admin_data_source.members_list = AsyncMock(return_value={"members": []})
        result = await connector._fetch_group_members("grp@t.com")
        assert result == []

    @pytest.mark.asyncio
    async def test_fetch_group_members_error(self, connector):
        connector.admin_data_source.members_list = AsyncMock(side_effect=RuntimeError("err"))
        with pytest.raises(RuntimeError):
            await connector._fetch_group_members("grp@t.com")


class TestMapDriveRoleToPermissionTypeFullCoverage:
    def test_owner(self, connector):
        assert connector._map_drive_role_to_permission_type("owner") == PermissionType.OWNER

    def test_organizer(self, connector):
        assert connector._map_drive_role_to_permission_type("organizer") == PermissionType.OWNER

    def test_writer(self, connector):
        assert connector._map_drive_role_to_permission_type("writer") == PermissionType.WRITE

    def test_fileorganizer(self, connector):
        assert connector._map_drive_role_to_permission_type("fileOrganizer") == PermissionType.WRITE

    def test_commenter(self, connector):
        assert connector._map_drive_role_to_permission_type("commenter") == PermissionType.READ

    def test_reader(self, connector):
        assert connector._map_drive_role_to_permission_type("reader") == PermissionType.READ

    def test_unknown_defaults_read(self, connector):
        assert connector._map_drive_role_to_permission_type("bizarre") == PermissionType.READ


class TestMapDrivePermissionTypeToEntityTypeFullCoverage:
    def test_user(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("user") == EntityType.USER

    def test_group(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("group") == EntityType.GROUP

    def test_domain(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("domain") is None

    def test_unknown_defaults_user(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("xyz") == EntityType.USER


class TestFetchPermissionsFullCoverage:
    @pytest.mark.asyncio
    async def test_fetch_permissions_basic(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "reader", "type": "user", "emailAddress": "u@t.com"},
            ]
        })
        perms, is_fallback, _ = await connector._fetch_permissions("file-1")
        assert len(perms) == 1
        assert perms[0].type == PermissionType.READ
        assert not is_fallback

    @pytest.mark.asyncio
    async def test_fetch_permissions_skips_deleted(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "reader", "type": "user", "emailAddress": "u@t.com", "deleted": True},
            ]
        })
        perms, _, _ = await connector._fetch_permissions("file-1")
        assert len(perms) == 0

    @pytest.mark.asyncio
    async def test_fetch_permissions_drive_http_error_raises(self, connector):
        resp = MagicMock()
        resp.status = 500
        http_err = HttpError(resp, b"Server Error")
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_err)
        with pytest.raises(HttpError):
            await connector._fetch_permissions("drive-1", is_drive=True)

    @pytest.mark.asyncio
    async def test_fetch_permissions_file_403_insufficient_with_user(self, connector):
        resp = MagicMock()
        resp.status = HttpStatusCode.FORBIDDEN.value
        http_err = HttpError(resp, b"Forbidden")
        http_err.error_details = [{"reason": "insufficientFilePermissions"}]
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_err)
        perms, is_fallback, _ = await connector._fetch_permissions("file-1", is_drive=False, user_email="u@t.com")
        assert is_fallback is True
        assert len(perms) == 1
        assert perms[0].email == "u@t.com"

    @pytest.mark.asyncio
    async def test_fetch_permissions_file_403_no_user(self, connector):
        resp = MagicMock()
        resp.status = HttpStatusCode.FORBIDDEN.value
        http_err = HttpError(resp, b"Forbidden")
        http_err.error_details = [{"reason": "insufficientFilePermissions"}]
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_err)
        perms, is_fallback, _ = await connector._fetch_permissions("file-1", is_drive=False)
        assert is_fallback is True, "a failed read keeps the stored grants"
        assert perms == []

    @pytest.mark.asyncio
    async def test_fetch_permissions_file_other_http_error(self, connector):
        resp = MagicMock()
        resp.status = 500
        http_err = HttpError(resp, b"Server Error")
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_err)
        # A failed read is not an empty ACL: it raises, so the item is read again.
        with pytest.raises(HttpError):
            await connector._fetch_permissions("file-1", is_drive=False)

    @pytest.mark.asyncio
    async def test_fetch_permissions_file_generic_error(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=RuntimeError("oops"))
        # A failed read is not an empty ACL: it raises, so the item is read again.
        with pytest.raises(RuntimeError):
            await connector._fetch_permissions("file-1", is_drive=False)

    @pytest.mark.asyncio
    async def test_fetch_permissions_anyone_adds_fallback_for_user(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "reader", "type": "anyone"},
            ]
        })
        perms, is_fallback, _ = await connector._fetch_permissions("file-1", user_email="u@t.com")
        assert is_fallback is True
        assert any(p.email == "u@t.com" for p in perms)

    @pytest.mark.asyncio
    async def test_fetch_permissions_anyone_no_duplicate_for_existing_user(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "reader", "type": "anyone"},
                {"id": "p2", "role": "writer", "type": "user", "emailAddress": "u@t.com"},
            ]
        })
        perms, is_fallback, _ = await connector._fetch_permissions("file-1", user_email="u@t.com")
        assert is_fallback is False

    @pytest.mark.asyncio
    async def test_fetch_permissions_pagination(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=[
            {"permissions": [{"id": "p1", "role": "reader", "type": "user", "emailAddress": "a@t.com"}], "nextPageToken": "tok"},
            {"permissions": [{"id": "p2", "role": "writer", "type": "user", "emailAddress": "b@t.com"}]},
        ])
        perms, _, _ = await connector._fetch_permissions("file-1")
        assert len(perms) == 2

    @pytest.mark.asyncio
    async def test_fetch_permissions_with_custom_data_source(self, connector):
        custom_ds = AsyncMock()
        custom_ds.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "owner", "type": "user", "emailAddress": "x@t.com"}]
        })
        perms, _, _ = await connector._fetch_permissions("file-1", drive_data_source=custom_ds)
        custom_ds.permissions_list.assert_awaited_once()
        assert len(perms) == 1


class TestCreateAndSyncSharedDriveRecordGroupFullCoverage:
    @pytest.mark.asyncio
    async def test_skip_drive_without_id(self, connector):
        await connector._create_and_sync_shared_drive_record_group({"name": "NoDrive"})
        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_record_group(self, connector):
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        drive = {"id": "d1", "name": "Team Drive", "createdTime": "2024-06-01T00:00:00Z"}
        await connector._create_and_sync_shared_drive_record_group(drive)
        connector.data_entities_processor.on_new_record_groups.assert_awaited_once()
        args = connector.data_entities_processor.on_new_record_groups.call_args[0][0]
        rg, perms = args[0]
        assert rg.name == "Team Drive"
        assert rg.external_group_id == "d1"

    @pytest.mark.asyncio
    async def test_bad_created_time(self, connector):
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        drive = {"id": "d1", "name": "Drive", "createdTime": "invalid-date"}
        await connector._create_and_sync_shared_drive_record_group(drive)
        connector.data_entities_processor.on_new_record_groups.assert_awaited_once()


class TestSyncRecordGroupsFullCoverage:
    @pytest.mark.asyncio
    async def test_no_drive_source(self, connector):
        connector.drive_data_source = None
        with pytest.raises(ValueError, match="Drive data source not initialized"):
            await connector._sync_record_groups()

    @pytest.mark.asyncio
    async def test_sync_shared_and_personal(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={
            "drives": [{"id": "d1", "name": "Shared"}]
        })
        connector._create_and_sync_shared_drive_record_group = AsyncMock()
        connector._create_personal_record_group = AsyncMock()
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        connector.synced_users = [user]
        result = await connector._sync_record_groups()
        assert len(result) == 1
        connector._create_and_sync_shared_drive_record_group.assert_awaited_once()
        connector._create_personal_record_group.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_continues_on_shared_drive_error(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={
            "drives": [{"id": "d1", "name": "Bad"}, {"id": "d2", "name": "Good"}]
        })
        connector._create_and_sync_shared_drive_record_group = AsyncMock(
            side_effect=[RuntimeError("fail"), None]
        )
        connector._create_personal_record_group = AsyncMock()
        connector.synced_users = []
        result = await connector._sync_record_groups()
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_pagination(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(side_effect=[
            {"drives": [{"id": "d1", "name": "D1"}], "nextPageToken": "t"},
            {"drives": [{"id": "d2", "name": "D2"}]},
        ])
        connector._create_and_sync_shared_drive_record_group = AsyncMock()
        connector._create_personal_record_group = AsyncMock()
        connector.synced_users = []
        result = await connector._sync_record_groups()
        assert len(result) == 2


class TestCreatePersonalRecordGroupFullCoverage:
    @pytest.mark.asyncio
    async def test_creates_my_drive_and_shared_with_me(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = AsyncMock()
            mock_client.get_client.return_value = MagicMock()
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            from app.sources.external.google.drive.drive import GoogleDriveDataSource
            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource"
            ) as MockDDS:
                mock_dds = AsyncMock()
                mock_dds.files_get = AsyncMock(return_value={"id": "root-id"})
                MockDDS.return_value = mock_dds

                user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                               email="u@t.com", full_name="User One", is_active=True)
                await connector._create_personal_record_group(user)
                connector.data_entities_processor.on_new_record_groups.assert_awaited_once()
                args = connector.data_entities_processor.on_new_record_groups.call_args[0][0]
                assert len(args) == 2
                assert "My Drive" in args[0][0].description or "Drive" in args[0][0].name
                assert "Shared with Me" in args[1][0].description

    @pytest.mark.asyncio
    async def test_raises_if_no_drive_id(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = AsyncMock()
            mock_client.get_client.return_value = MagicMock()
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource"
            ) as MockDDS:
                mock_dds = AsyncMock()
                mock_dds.files_get = AsyncMock(return_value={})
                MockDDS.return_value = mock_dds

                user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                               email="u@t.com", full_name="User One", is_active=True)
                with pytest.raises(Exception):
                    await connector._create_personal_record_group(user)


class TestParseDatetimeFullCoverage:
    def test_string_date(self, connector):
        result = connector._parse_datetime("2025-01-15T00:00:00Z")
        assert result is not None
        assert isinstance(result, int)

    def test_none_returns_none(self, connector):
        assert connector._parse_datetime(None) is None

    def test_invalid_string(self, connector):
        assert connector._parse_datetime("not-a-date") is None

    def test_datetime_object(self, connector):
        dt = datetime(2025, 1, 15, tzinfo=timezone.utc)
        result = connector._parse_datetime(dt)
        assert result is not None


class TestPassDateFiltersFullCoverage:
    def test_no_filters_passes(self, connector):
        meta = _make_file_metadata()
        assert connector._pass_date_filters(meta) is True

    def test_folder_always_passes(self, connector):
        meta = _make_file_metadata(mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value)
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso.return_value = ("2030-01-01T00:00:00Z", None)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(return_value=mock_filter)
        assert connector._pass_date_filters(meta) is True

    def test_created_before_start_fails(self, connector):
        meta = _make_file_metadata(created_time="2020-01-01T00:00:00Z")
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso.return_value = ("2024-01-01T00:00:00Z", None)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: mock_filter if k == SyncFilterKey.CREATED else None)
        assert connector._pass_date_filters(meta) is False

    def test_created_after_end_fails(self, connector):
        meta = _make_file_metadata(created_time="2026-01-01T00:00:00Z")
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso.return_value = (None, "2025-01-01T00:00:00Z")
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: mock_filter if k == SyncFilterKey.CREATED else None)
        assert connector._pass_date_filters(meta) is False

    def test_modified_before_start_fails(self, connector):
        meta = _make_file_metadata(modified_time="2020-01-01T00:00:00Z")
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso.return_value = ("2024-01-01T00:00:00Z", None)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: mock_filter if k == SyncFilterKey.MODIFIED else None)
        assert connector._pass_date_filters(meta) is False


class TestPassExtensionFilterFullCoverage:
    def test_no_filter_passes(self, connector):
        meta = _make_file_metadata()
        assert connector._pass_extension_filter(meta) is True

    def test_folder_always_passes(self, connector):
        meta = _make_file_metadata(mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value)
        assert connector._pass_extension_filter(meta) is True

    def test_in_filter_allows_matching(self, connector):
        meta = _make_file_metadata(file_extension="pdf")
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf", "docx"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is True

    def test_in_filter_rejects_non_matching(self, connector):
        meta = _make_file_metadata(file_extension="zip")
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf", "docx"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is False

    def test_not_in_filter_allows_non_matching(self, connector):
        meta = _make_file_metadata(file_extension="zip")
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf", "docx"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.NOT_IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is True

    def test_google_doc_mime_type_in_filter(self, connector):
        meta = _make_file_metadata(mime_type=MimeTypes.GOOGLE_DOCS.value, file_extension=None)
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = [MimeTypes.GOOGLE_DOCS.value]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is True

    def test_no_extension_in_filter_fails(self, connector):
        meta = {"id": "f1", "name": "noext", "mimeType": "text/plain"}
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is False

    def test_no_extension_not_in_filter_passes(self, connector):
        meta = {"id": "f1", "name": "noext", "mimeType": "text/plain"}
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.NOT_IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is True

    def test_extension_from_name(self, connector):
        meta = {"id": "f1", "name": "file.docx", "mimeType": "application/doc"}
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["docx"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: mock_filter if k == SyncFilterKey.FILE_EXTENSIONS else None
        )
        assert connector._pass_extension_filter(meta) is True


class TestProcessDriveItemFullCoverage:
    @pytest.mark.asyncio
    async def test_skip_no_id(self, connector):
        result = await connector._process_drive_item({}, "uid", "u@t.com", "d1")
        assert result is None

    @pytest.mark.asyncio
    async def test_new_file(self, connector):
        meta = _make_file_metadata(parents=["parent-1"])
        connector._fetch_permissions = AsyncMock(return_value=([
            Permission(email="u@t.com", type=PermissionType.READ, entity_type=EntityType.USER)
        ], False, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result is not None
        assert result.is_new is True
        assert result.record.record_name == "test.txt"

    @pytest.mark.asyncio
    async def test_existing_file_no_change(self, connector):
        existing = _make_record(record_name="test.txt", external_revision_id="rev-1", parent_external_record_id="parent-1")
        existing.indexing_status = "indexed"
        existing.extraction_status = "done"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing
        )
        meta = _make_file_metadata(parents=["parent-1"])
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result is not None
        assert result.is_new is False

    @pytest.mark.asyncio
    async def test_existing_file_content_changed(self, connector):
        existing = _make_record(record_name="test.txt", external_revision_id="rev-old")
        existing.indexing_status = "indexed"
        existing.extraction_status = "done"
        existing.parent_external_record_id = "parent-1"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing
        )
        meta = _make_file_metadata(parents=["parent-1"])
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result.is_updated is True
        assert result.content_changed is True

    @pytest.mark.asyncio
    async def test_existing_file_name_changed(self, connector):
        existing = _make_record(record_name="old_name.txt", external_revision_id="rev-1")
        existing.indexing_status = "indexed"
        existing.extraction_status = "done"
        existing.parent_external_record_id = "parent-1"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing
        )
        meta = _make_file_metadata(parents=["parent-1"])
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result.metadata_changed is True

    @pytest.mark.asyncio
    async def test_shared_with_me_detection(self, connector):
        meta = _make_file_metadata(shared=True, owners=[{"emailAddress": "other@t.com"}])
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result.record.shared_with_me_record_group_ids == ["0S:u@t.com"]

    @pytest.mark.asyncio
    async def test_date_filter_skip(self, connector):
        connector._pass_date_filters = MagicMock(return_value=False)
        meta = _make_file_metadata()
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result is None

    @pytest.mark.asyncio
    async def test_extension_filter_skip(self, connector):
        connector._pass_extension_filter = MagicMock(return_value=False)
        meta = _make_file_metadata()
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result is None

    @pytest.mark.asyncio
    async def test_fallback_permissions(self, connector):
        existing = _make_record()
        existing.parent_external_record_id = "parent-1"
        existing.indexing_status = "indexed"
        existing.extraction_status = "done"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing
        )
        meta = _make_file_metadata(parents=["parent-1"])
        connector._fetch_permissions = AsyncMock(return_value=([
            Permission(email="u@t.com", type=PermissionType.READ, entity_type=EntityType.USER)
        ], True, []))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        connector.data_entities_processor.add_permission_to_record.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_error_returns_none(self, connector):
        meta = _make_file_metadata()
        connector._pass_date_filters = MagicMock(side_effect=Exception("boom"))
        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")
        assert result is None


class TestProcessDriveItemsGeneratorFullCoverage:
    @pytest.mark.asyncio
    async def test_yields_records(self, connector):
        meta = _make_file_metadata()
        update = RecordUpdate(
            record=MagicMock(is_shared=False, shared_with_me_record_group_ids=[]),
            is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            new_permissions=[]
        )
        connector._process_drive_item = AsyncMock(return_value=update)
        results = []
        async for item in connector._process_drive_items_generator([meta], "uid", "u@t.com", "d1"):
            results.append(item)
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_skips_none_results(self, connector):
        connector._process_drive_item = AsyncMock(return_value=None)
        results = []
        async for item in connector._process_drive_items_generator([{}], "uid", "u@t.com", "d1"):
            results.append(item)
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_auto_index_off_shared(self, connector):
        record = MagicMock(is_shared=True, shared_with_me_record_group_ids=[])
        update = RecordUpdate(
            record=record, is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            new_permissions=[]
        )
        connector._process_drive_item = AsyncMock(return_value=update)
        mock_filter = MagicMock()
        mock_filter.is_enabled = MagicMock(return_value=False)
        connector.indexing_filters = mock_filter
        results = []
        async for item in connector._process_drive_items_generator([_make_file_metadata()], "uid", "u@t.com", "d1"):
            results.append(item)
        assert record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestHandleRecordUpdatesFullCoverage:
    @pytest.mark.asyncio
    async def test_deleted(self, connector):
        existing = MagicMock()
        existing.id = "rec-f1"
        existing.record_name = "f1"
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=existing
        )
        update = RecordUpdate(
            record=None, is_new=False, is_updated=False, is_deleted=True,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            external_record_id="f1"
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_deleted.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_metadata_changed(self, connector):
        record = MagicMock()
        record.record_name = "test"
        update = RecordUpdate(
            record=record, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=True, content_changed=False, permissions_changed=False
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_metadata_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_content_changed(self, connector):
        record = MagicMock()
        record.record_name = "test"
        update = RecordUpdate(
            record=record, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=False, content_changed=True, permissions_changed=False
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_content_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_permissions_changed(self, connector):
        record = MagicMock()
        record.record_name = "test"
        update = RecordUpdate(
            record=record, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=True,
            new_permissions=[Permission(email="u@t.com", type=PermissionType.READ, entity_type=EntityType.USER)]
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_updated_record_permissions.assert_awaited_once()


class TestProcessDriveFilesBatchFullCoverage:
    @pytest.mark.asyncio
    async def test_processes_files(self, connector):
        record = MagicMock()
        perms = []
        update = RecordUpdate(
            record=record, is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            new_permissions=perms
        )

        async def gen(*a, **kw):
            yield (record, perms, update)

        connector._process_drive_items_generator = gen
        batch_records, batch_count, total = await connector._process_drive_files_batch(
            files=[{}], user_id="uid", user_email="u@t.com", drive_id="d1",
            is_shared_drive=False, context_name="test", batch_records=[], batch_count=0, total_counter=0
        )
        assert len(batch_records) == 1
        assert total == 1

    @pytest.mark.asyncio
    async def test_handles_deleted_records(self, connector):
        update = RecordUpdate(
            record=None, is_new=False, is_updated=False, is_deleted=True,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            external_record_id="f1"
        )
        connector._handle_record_updates = AsyncMock()

        async def gen(*a, **kw):
            yield (None, [], update)

        connector._process_drive_items_generator = gen
        batch_records, batch_count, total = await connector._process_drive_files_batch(
            files=[{}], user_id="uid", user_email="u@t.com", drive_id="d1",
            is_shared_drive=False, context_name="test", batch_records=[], batch_count=0, total_counter=0
        )
        connector._handle_record_updates.assert_awaited_once()
        assert len(batch_records) == 0


class TestProcessRemainingBatchRecordsFullCoverage:
    @pytest.mark.asyncio
    async def test_processes_remaining(self, connector):
        batch = [("rec", "perms")]
        result, count = await connector._process_remaining_batch_records(batch, "test")
        connector.data_entities_processor.on_new_records.assert_awaited_once()
        assert result == []
        assert count == 0

    @pytest.mark.asyncio
    async def test_empty_batch(self, connector):
        result, count = await connector._process_remaining_batch_records([], "test")
        connector.data_entities_processor.on_new_records.assert_not_awaited()
        assert result == []


class TestHandleDriveErrorFullCoverage:
    @pytest.mark.asyncio
    async def test_http_403_team_drive_membership_required(self, connector):
        resp = MagicMock()
        resp.status = HttpStatusCode.FORBIDDEN.value
        err = HttpError(resp, b"Forbidden")
        err.error_details = [{"reason": "teamDriveMembershipRequired"}]
        result = await connector._handle_drive_error(err, "Drive", "d1")
        assert result is True

    @pytest.mark.asyncio
    async def test_http_other_error(self, connector):
        resp = MagicMock()
        resp.status = 500
        err = HttpError(resp, b"Error")
        result = await connector._handle_drive_error(err, "Drive", "d1")
        assert result is True

    @pytest.mark.asyncio
    async def test_generic_error(self, connector):
        err = RuntimeError("oops")
        result = await connector._handle_drive_error(err, "Drive", "d1")
        assert result is True


class TestProcessUsersInBatchesFullCoverage:
    @pytest.mark.asyncio
    async def test_filters_active_users(self, connector):
        active = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                         email="u1@t.com", full_name="U1", is_active=True)
        inactive = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u2",
                           email="u2@t.com", full_name="U2", is_active=True)
        connector.data_entities_processor.get_all_active_users = AsyncMock(return_value=[active])
        connector._run_sync_with_yield = AsyncMock()
        await connector._process_users_in_batches([active, inactive])
        connector._run_sync_with_yield.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_empty_users(self, connector):
        connector.data_entities_processor.get_all_active_users = AsyncMock(return_value=[])
        connector._run_sync_with_yield = AsyncMock()
        await connector._process_users_in_batches([])
        connector._run_sync_with_yield.assert_not_awaited()


class TestTestConnectionAndAccessFullCoverage:
    @pytest.mark.asyncio
    async def test_returns_true_when_initialized(self, connector):
        result = await connector.test_connection_and_access()
        assert result is True

    @pytest.mark.asyncio
    async def test_returns_false_no_drive_source(self, connector):
        connector.drive_data_source = None
        result = await connector.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_no_admin_source(self, connector):
        connector.admin_data_source = None
        result = await connector.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_no_clients(self, connector):
        connector.drive_client = None
        connector.admin_client = None
        result = await connector.test_connection_and_access()
        assert result is False


class TestGetSignedUrlFullCoverage:
    def test_raises_not_implemented(self, connector):
        with pytest.raises(NotImplementedError):
            connector.get_signed_url(MagicMock())


class TestRunIncrementalSyncFullCoverage:
    @pytest.mark.asyncio
    async def test_raises_not_implemented(self, connector):
        with pytest.raises(NotImplementedError):
            await connector.run_incremental_sync()


class TestHandleWebhookNotificationFullCoverage:
    def test_raises_not_implemented(self, connector):
        with pytest.raises(NotImplementedError):
            connector.handle_webhook_notification({})


class TestGetFilterOptionsFullCoverage:
    @pytest.mark.asyncio
    async def test_raises_for_unknown_key(self, connector):
        with pytest.raises(ValueError, match="Unsupported filter key"):
            await connector.get_filter_options("key")


class TestReindexRecordsFullCoverage:
    @pytest.mark.asyncio
    async def test_empty_records(self, connector):
        await connector.reindex_records([])

    @pytest.mark.asyncio
    async def test_no_drive_source(self, connector):
        connector.drive_data_source = None
        with pytest.raises(Exception, match="Drive data source not initialized"):
            await connector.reindex_records([_make_record()])

    @pytest.mark.asyncio
    async def test_reindex_with_updated_records(self, connector):
        record = _make_record()
        updated_file = MagicMock()
        updated_file.id = "rec-1"
        connector._check_and_fetch_updated_record = AsyncMock(
            return_value=(updated_file, [])
        )
        await connector.reindex_records([record])
        connector.data_entities_processor.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reindex_non_updated_records(self, connector):
        record = _make_record()
        connector._check_and_fetch_updated_record = AsyncMock(return_value=None)
        await connector.reindex_records([record])
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reindex_continues_on_check_error(self, connector):
        r1 = _make_record(record_id="r1")
        r2 = _make_record(record_id="r2")
        connector._check_and_fetch_updated_record = AsyncMock(
            side_effect=[RuntimeError("fail"), None]
        )
        await connector.reindex_records([r1, r2])
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once()


class TestCheckAndFetchUpdatedRecordFullCoverage:
    @pytest.mark.asyncio
    async def test_missing_file_id(self, connector):
        record = _make_record(external_id=None)
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_no_user_with_permission(self, connector):
        record = _make_record()
        provider = _make_mock_data_store_provider(user_with_perm=None)
        connector.data_store_provider = provider
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_user_without_email(self, connector):
        user_perm = MagicMock()
        user_perm.email = None
        user_perm.source_user_id = None
        provider = _make_mock_data_store_provider(user_with_perm=user_perm)
        connector.data_store_provider = provider
        record = _make_record()
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None


class TestCleanupFullCoverage:
    @pytest.mark.asyncio
    async def test_cleanup_clears_resources(self, connector):
        await connector.cleanup()
        assert connector.drive_data_source is None
        assert connector.admin_data_source is None
        assert connector.drive_client is None
        assert connector.admin_client is None
        assert connector.config is None


class TestStreamRecordFullCoverage:
    @pytest.mark.asyncio
    async def test_no_file_id_raises(self, connector):
        record = MagicMock(spec=Record)
        record.external_record_id = None
        record.record_name = "test"
        record.record_type = RecordType.FILE
        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(record)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    @pytest.mark.asyncio
    async def test_stream_regular_file(self, connector):
        record = MagicMock(spec=Record)
        record.external_record_id = "file-1"
        record.record_name = "test.pdf"
        record.id = "rec-1"

        user_mock = {"email": "u@t.com"}
        provider = _make_mock_data_store_provider(user_by_id=user_mock)
        connector.data_store_provider = provider

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_get = MagicMock()
        mock_get.execute.return_value = {"id": "file-1", "name": "test.pdf", "mimeType": "application/pdf"}
        mock_files.get.return_value = mock_get
        mock_get_media = MagicMock()
        mock_files.get_media.return_value = mock_get_media
        mock_service.files.return_value = mock_files
        connector._get_drive_service_for_user = AsyncMock(return_value=mock_service)
        connector._get_file_metadata_from_drive = AsyncMock(return_value={
            "mimeType": "application/pdf"
        })

        with patch(
            "app.connectors.sources.google.drive.team.connector.create_stream_record_response"
        ) as mock_stream:
            mock_stream.return_value = MagicMock()
            result = await connector.stream_record(record, user_id="user-1")
            mock_stream.assert_called_once()

    @pytest.mark.asyncio
    async def test_stream_google_workspace_export(self, connector):
        record = MagicMock(spec=Record)
        record.external_record_id = "file-1"
        record.record_name = "doc"
        record.id = "rec-1"

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_export = MagicMock()
        mock_files.export_media.return_value = mock_export
        mock_service.files.return_value = mock_files

        connector._get_drive_service_for_user = AsyncMock(return_value=mock_service)
        connector._get_file_metadata_from_drive = AsyncMock(return_value={
            "mimeType": "application/vnd.google-apps.document"
        })

        user_perm = MagicMock()
        user_perm.email = "u@t.com"
        provider = _make_mock_data_store_provider(user_with_perm=user_perm)
        connector.data_store_provider = provider

        with patch(
            "app.connectors.sources.google.drive.team.connector.create_stream_record_response"
        ) as mock_stream:
            mock_stream.return_value = MagicMock()
            result = await connector.stream_record(record)
            mock_stream.assert_called_once()

    @pytest.mark.asyncio
    async def test_stream_google_workspace_to_pdf(self, connector):
        record = MagicMock(spec=Record)
        record.external_record_id = "file-1"
        record.record_name = "doc"
        record.id = "rec-1"

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_export = MagicMock()
        mock_files.export_media.return_value = mock_export
        mock_service.files.return_value = mock_files

        connector._get_drive_service_for_user = AsyncMock(return_value=mock_service)
        connector._get_file_metadata_from_drive = AsyncMock(return_value={
            "mimeType": "application/vnd.google-apps.spreadsheet"
        })

        user_perm = MagicMock()
        user_perm.email = "u@t.com"
        provider = _make_mock_data_store_provider(user_with_perm=user_perm)
        connector.data_store_provider = provider

        with patch(
            "app.connectors.sources.google.drive.team.connector.create_stream_record_response"
        ) as mock_stream:
            mock_stream.return_value = MagicMock()
            result = await connector.stream_record(record, convertTo=MimeTypes.PDF.value)
            mock_stream.assert_called_once()


class TestGetDriveServiceForUserFullCoverage:
    @pytest.mark.asyncio
    async def test_with_user_email(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = AsyncMock()
            mock_client.get_client.return_value = MagicMock()
            MockGC.build_from_services = AsyncMock(return_value=mock_client)
            result = await connector._get_drive_service_for_user("u@t.com")
            assert result is not None

    @pytest.mark.asyncio
    async def test_without_user_email(self, connector):
        connector.drive_client = MagicMock()
        connector.drive_client.get_client.return_value = MagicMock()
        result = await connector._get_drive_service_for_user()
        assert result is not None

    @pytest.mark.asyncio
    async def test_no_client_raises(self, connector):
        connector.drive_client = None
        with pytest.raises(HTTPException):
            await connector._get_drive_service_for_user()

    @pytest.mark.asyncio
    async def test_impersonation_failure_raises(self, connector):
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            MockGC.build_from_services = AsyncMock(side_effect=RuntimeError("fail"))
            connector.drive_client = MagicMock()
            connector.drive_client.get_client.return_value = MagicMock()
            with pytest.raises(RuntimeError, match="fail"):
                await connector._get_drive_service_for_user("u@t.com")


class TestGetFileMetadataFromDriveFullCoverage:
    @pytest.mark.asyncio
    async def test_success(self, connector):
        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_get = MagicMock()
        mock_get.execute.return_value = {"id": "f1", "name": "test", "mimeType": "text/plain"}
        mock_files.get.return_value = mock_get
        mock_service.files.return_value = mock_files
        result = await connector._get_file_metadata_from_drive("f1", mock_service)
        assert result["id"] == "f1"

    @pytest.mark.asyncio
    async def test_not_found(self, connector):
        mock_service = MagicMock()
        mock_files = MagicMock()
        resp = MagicMock()
        resp.status = HttpStatusCode.NOT_FOUND.value
        mock_files.get.return_value.execute.side_effect = HttpError(resp, b"Not Found")
        mock_service.files.return_value = mock_files
        with pytest.raises(HTTPException) as exc_info:
            await connector._get_file_metadata_from_drive("f1", mock_service)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    @pytest.mark.asyncio
    async def test_other_http_error(self, connector):
        mock_service = MagicMock()
        mock_files = MagicMock()
        resp = MagicMock()
        resp.status = 500
        mock_files.get.return_value.execute.side_effect = HttpError(resp, b"Error")
        mock_service.files.return_value = mock_files
        with pytest.raises(HTTPException):
            await connector._get_file_metadata_from_drive("f1", mock_service)


class TestStreamGoogleApiRequestFullCoverage:
    @pytest.mark.asyncio
    async def test_stream_chunks(self, connector):
        mock_request = MagicMock()
        with patch(
            "app.connectors.sources.google.drive.team.connector.MediaIoBaseDownload"
        ) as MockDownloader:
            mock_dl = MagicMock()
            mock_dl.next_chunk.side_effect = [
                (MagicMock(), False),
                (MagicMock(), True),
            ]
            MockDownloader.return_value = mock_dl
            chunks = []
            async for chunk in connector._stream_google_api_request(mock_request):
                if chunk:
                    chunks.append(chunk)


class TestSyncPersonalDriveFullCoverage:
    @pytest.mark.asyncio
    async def test_full_sync(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        user_dds = AsyncMock()
        user_dds.about_get = AsyncMock(return_value={"user": {"permissionId": "p1", "emailAddress": "u@t.com"}})
        user_dds.files_get = AsyncMock(return_value={"id": "root-1"})
        user_dds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": "tok123"})
        user_dds.files_list = AsyncMock(return_value={"files": []})

        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.drive_delta_sync_point.update_sync_point = AsyncMock()

        connector._process_drive_files_batch = AsyncMock(return_value=([], 0, 0))
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))

        await connector.sync_personal_drive(user, user_dds, "p1", "root-1")
        connector.drive_delta_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_incremental_sync(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        user_dds = AsyncMock()
        user_dds.changes_list = AsyncMock(return_value={
            "changes": [],
            "newStartPageToken": "new-tok"
        })

        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "old-tok-123456789012345"}
        )
        connector.drive_delta_sync_point.update_sync_point = AsyncMock()

        connector._process_drive_files_batch = AsyncMock(return_value=([], 0, 0))
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))

        await connector.sync_personal_drive(user, user_dds, "p1", "root-1")
        connector.drive_delta_sync_point.update_sync_point.assert_awaited_once()


class TestSyncSharedDrivesFullCoverage:
    @pytest.mark.asyncio
    async def test_no_shared_drives(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        user_dds = AsyncMock()
        user_dds.drives_list = AsyncMock(return_value={"drives": []})
        await connector.sync_shared_drives(user, user_dds, "p1")

    @pytest.mark.asyncio
    async def test_with_shared_drives_full_sync(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        user_dds = AsyncMock()
        user_dds.drives_list = AsyncMock(return_value={
            "drives": [{"id": "sd1", "name": "Shared"}]
        })
        user_dds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": "tok"})
        user_dds.files_list = AsyncMock(return_value={"files": []})

        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.drive_delta_sync_point.update_sync_point = AsyncMock()

        connector._process_drive_files_batch = AsyncMock(return_value=([], 0, 0))
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))

        await connector.sync_shared_drives(user, user_dds, "p1")
        connector.drive_delta_sync_point.update_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_team_drive_membership_required_skip(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        user_dds = AsyncMock()
        user_dds.drives_list = AsyncMock(return_value={
            "drives": [{"id": "sd1", "name": "NoAccess"}]
        })

        err = RuntimeError("nope")
        err.error_details = [{"reason": "teamDriveMembershipRequired"}]

        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(side_effect=err)

        await connector.sync_shared_drives(user, user_dds, "p1")


class TestRunSyncWithYieldFullCoverage:
    @pytest.mark.asyncio
    async def test_calls_personal_and_shared(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = AsyncMock()
            mock_client.get_client.return_value = MagicMock()
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource"
            ) as MockDDS:
                mock_dds = AsyncMock()
                mock_dds.about_get = AsyncMock(return_value={
                    "user": {"permissionId": "p1", "emailAddress": "u@t.com"}
                })
                mock_dds.files_get = AsyncMock(return_value={"id": "root-1"})
                mock_dds.drives_list = AsyncMock(return_value={"drives": []})
                MockDDS.return_value = mock_dds

                connector.sync_personal_drive = AsyncMock()
                connector.sync_shared_drives = AsyncMock()
                await connector._run_sync_with_yield(user)
                connector.sync_personal_drive.assert_awaited_once()
                connector.sync_shared_drives.assert_awaited_once()


class TestSharedWithMeFromSharedDrive:
    """Items living in a shared drive that reached the user via an individual grant."""

    @pytest.mark.asyncio
    async def test_force_flag_classifies_shared_drive_item(self, connector):
        # Drive leaves `shared` unpopulated on shared drive items, so without the flag the
        # item is misread as "not shared with anyone" and never gets its 0S: group.
        meta = _make_file_metadata(owners=[{"emailAddress": "owner@other-tenant.com"}])
        meta["driveId"] = "foreign-drive"
        meta["sharedWithMeTime"] = "2025-02-01T00:00:00Z"
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(
            meta, "uid", "u@t.com", "d1", force_shared_with_me=True
        )

        assert result.record.shared_with_me_record_group_ids == ["0S:u@t.com"]
        assert result.record.external_record_group_id is None
        assert result.record.is_shared is True

    @pytest.mark.asyncio
    async def test_grant_keeps_an_item_a_member_filed_under_its_drive(
        self, connector: GoogleDriveTeamConnector
    ) -> None:
        # This run's admin drive listing missed sd-1 (a new drive), so the grantee's
        # pass sees it as an unsynced drive. A member's pass already filed the folder
        # under sd-1; the grant only adds the grantee's 0S: group.
        existing = _make_record(external_id="folder-1", external_record_group_id="sd-1")
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        meta = _make_file_metadata(file_id="folder-1", parents=["sd-1"])
        meta["driveId"] = "sd-1"
        meta["capabilities"] = {"canShare": True}  # a reader who can list its sharing
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(
            meta, "uid", "grantee@t.com", "root-1", force_shared_with_me=True
        )

        assert result.record.external_record_group_id == "sd-1"
        assert result.record.parent_external_record_id is None
        assert result.record.parent_record_type is None
        assert result.record.shared_with_me_record_group_ids == ["0S:grantee@t.com"]
        assert connector._fetch_permissions.await_args.kwargs["inherits_from_drive"] is True

    @pytest.mark.asyncio
    async def test_grant_keeps_the_parent_folder_of_a_nested_item(
        self, connector: GoogleDriveTeamConnector
    ) -> None:
        existing = _make_record(
            external_id="file-1", external_record_group_id="sd-1", parent_external_record_id="folder-1"
        )
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        meta = _make_file_metadata(parents=["folder-1"])
        meta["driveId"] = "sd-1"
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(
            meta, "uid", "grantee@t.com", "root-1", force_shared_with_me=True
        )

        assert result.record.external_record_group_id == "sd-1"
        assert result.record.parent_external_record_id == "folder-1"

    @pytest.mark.asyncio
    async def test_grant_keeps_the_stored_parent_when_drive_hides_it(
        self, connector: GoogleDriveTeamConnector
    ) -> None:
        # The grantee cannot see the folder above the file, so Drive sends no `parents`.
        existing = _make_record(
            external_id="file-1", external_record_group_id="sd-1", parent_external_record_id="folder-1"
        )
        existing.parent_record_type = RecordType.FILE
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        meta = _make_file_metadata()
        meta["driveId"] = "sd-1"
        connector._reads_as_drive_member = AsyncMock(return_value=False)  # a grantee, not a member
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(
            meta, "uid", "grantee@t.com", "root-1", force_shared_with_me=True
        )

        assert result.record.external_record_group_id == "sd-1"
        assert result.record.parent_external_record_id == "folder-1"
        assert result.record.parent_record_type == RecordType.FILE

    @pytest.mark.asyncio
    async def test_grant_into_an_enumerated_drive_keeps_the_hidden_parent(
        self, connector: GoogleDriveTeamConnector
    ) -> None:
        # sd-1 is in this run's listing, so the grantee's pass runs as a shared drive
        # pass; Drive still sends no `parents` because the grantee cannot see the folder.
        existing = _make_record(
            external_id="file-1", external_record_group_id="sd-1", parent_external_record_id="folder-1"
        )
        existing.parent_record_type = RecordType.FILE
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        meta = _make_file_metadata()
        meta["driveId"] = "sd-1"
        meta["capabilities"] = {"canShare": True}  # a reader who can list its sharing
        connector._reads_as_drive_member = AsyncMock(return_value=False)  # a grantee, not a member
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(
            meta, "uid", "grantee@t.com", "sd-1", is_shared_drive=True, force_shared_with_me=True
        )

        assert result.record.external_record_group_id == "sd-1"
        assert result.record.parent_external_record_id == "folder-1"
        assert result.record.parent_record_type == RecordType.FILE
        assert result.metadata_changed is False

    @pytest.mark.asyncio
    async def test_a_real_move_in_the_drive_is_still_a_metadata_change(
        self, connector: GoogleDriveTeamConnector
    ) -> None:
        existing = _make_record(
            external_id="file-1", external_record_group_id="sd-1", parent_external_record_id="folder-1"
        )
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        meta = _make_file_metadata(parents=["folder-2"])
        meta["driveId"] = "sd-1"
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(
            meta, "uid", "grantee@t.com", "sd-1", is_shared_drive=True, force_shared_with_me=True
        )

        assert result.metadata_changed is True
        assert result.record.parent_external_record_id == "folder-2"

    @pytest.mark.asyncio
    async def test_member_pass_files_a_standalone_item_under_its_drive(
        self, connector: GoogleDriveTeamConnector
    ) -> None:
        # The grantee synced first, while the run's admin listing missed sd-1, and
        # stored the folder standalone with the drive id as its parent.
        existing = _make_record(
            external_id="folder-1", external_record_group_id=None, parent_external_record_id="sd-1"
        )
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        meta = _make_file_metadata(file_id="folder-1", parents=["sd-1"])
        meta["driveId"] = "sd-1"
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(
            meta, "uid", "member@t.com", "sd-1", is_shared_drive=True
        )

        assert result.is_updated is True
        assert result.metadata_changed is True
        assert result.record.external_record_group_id == "sd-1"
        assert result.record.parent_external_record_id is None

    @pytest.mark.asyncio
    async def test_sharee_pass_on_a_my_drive_item_is_not_a_placement_change(
        self, connector: GoogleDriveTeamConnector
    ) -> None:
        # The owner's pass files it under their My Drive; the sharee's pass must not
        # count its own standalone placement as a change, or the two passes would
        # keep moving the item.
        existing = _make_record(external_record_group_id="owner-root", parent_external_record_id="parent-1")
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        meta = _make_file_metadata(parents=["parent-1"], owners=[{"emailAddress": "owner@t.com"}])
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(meta, "uid", "sharee@t.com", "sharee-root")

        assert result.record.external_record_group_id is None
        assert result.metadata_changed is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored_group", [None, "root-1", "sd-other"])
    async def test_grant_still_leaves_an_item_not_filed_under_its_drive_standalone(
        self, connector: GoogleDriveTeamConnector, stored_group: str | None
    ) -> None:
        existing = _make_record(external_id="folder-1", external_record_group_id=stored_group)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        meta = _make_file_metadata(file_id="folder-1", parents=["sd-1"])
        meta["driveId"] = "sd-1"
        connector.drive_data_source.files_get = AsyncMock(return_value=meta)  # asked by id, Drive says the same
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(
            meta, "uid", "grantee@t.com", "root-1", force_shared_with_me=True
        )

        assert result.record.external_record_group_id is None
        assert result.record.parent_external_record_id == "sd-1"

    @pytest.mark.asyncio
    async def test_grant_into_a_drive_the_filter_now_excludes_is_standalone(
        self, connector: GoogleDriveTeamConnector
    ) -> None:
        drive_filter = MagicMock()
        drive_filter.is_empty.return_value = False
        drive_filter.value = ["sd-1"]
        drive_filter.get_operator.return_value = MagicMock(value=FilterOperator.NOT_IN)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(
            side_effect=lambda k: drive_filter if k == SyncFilterKey.DRIVE_IDS else None
        )
        existing = _make_record(external_id="folder-1", external_record_group_id="sd-1")
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        meta = _make_file_metadata(file_id="folder-1", parents=["sd-1"])
        meta["driveId"] = "sd-1"
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(
            meta, "uid", "grantee@t.com", "root-1", force_shared_with_me=True
        )

        assert result.record.external_record_group_id is None

    @pytest.mark.asyncio
    async def test_without_force_flag_no_shared_with_me_group(self, connector):
        meta = _make_file_metadata(owners=[{"emailAddress": "owner@other-tenant.com"}])
        meta["driveId"] = "foreign-drive"
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")

        assert result.record.shared_with_me_record_group_ids == []

    @pytest.mark.asyncio
    async def test_sweep_skips_member_drives_and_personal_shares(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)

        personal_share = _make_file_metadata(file_id="personal-share")
        member_item = _make_file_metadata(file_id="member-item")
        member_item["driveId"] = "member-drive"
        granted_item = _make_file_metadata(file_id="granted-item")
        granted_item["driveId"] = "foreign-drive"

        user_dds = AsyncMock()
        user_dds.files_list = AsyncMock(return_value={
            "files": [personal_share, member_item, granted_item]
        })
        connector._process_drive_files_batch = AsyncMock(return_value=([], 0, 1))
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))

        await connector.sync_shared_with_me(
            user, user_dds, "p1", "root-1", member_drive_ids={"member-drive"}
        )

        kwargs = connector._process_drive_files_batch.await_args.kwargs
        # The personal share is already in the caller's own listing; the member drive is
        # walked by sync_shared_drives.
        assert [f["id"] for f in kwargs["files"]] == ["granted-item"]
        assert kwargs["force_shared_with_me"] is True
        assert user_dds.files_list.await_args.kwargs["q"] == (
            "sharedWithMe = true and trashed = false"
        )

    @pytest.mark.asyncio
    async def test_grant_into_enumerated_drive_keeps_its_record_group(self, connector):
        # A drive with a record group must not be detached by an individual grant: the
        # record stays filed under the drive and gains the grantee 0S: group on top.
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        connector._synced_drive_ids = {"known-drive"}

        in_known_drive = _make_file_metadata(file_id="in-known-drive")
        in_known_drive["driveId"] = "known-drive"
        in_foreign_drive = _make_file_metadata(file_id="in-foreign-drive")
        in_foreign_drive["driveId"] = "foreign-drive"

        connector._process_drive_files_batch = AsyncMock(return_value=([], 0, 1))

        await connector._process_shared_with_me_items(
            items=[in_known_drive, in_foreign_drive],
            user=user,
            user_permission_id="p1",
            personal_drive_id="root-1",
            context_name="ctx",
            batch_records=[],
            batch_count=0,
            total_counter=0,
            drive_data_source=AsyncMock(),
        )

        by_id = {
            call.kwargs["files"][0]["id"]: call.kwargs
            for call in connector._process_drive_files_batch.await_args_list
        }
        assert by_id["in-known-drive"]["is_shared_drive"] is True
        assert by_id["in-known-drive"]["drive_id"] == "known-drive"
        assert by_id["in-foreign-drive"]["is_shared_drive"] is False
        assert by_id["in-foreign-drive"]["drive_id"] == "root-1"
        assert all(k["force_shared_with_me"] for k in by_id.values())

    @pytest.mark.asyncio
    async def test_removal_revokes_even_inside_an_enumerated_drive(self, connector):
        # Losing access to an item filed under a shared drive still revokes this user's
        # edge. Only their direct USER edge is dropped, so group- and drive-derived
        # access is untouched, and a stale grant is the worse way to be wrong.
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        connector._synced_drive_ids = {"known-drive"}
        # A drive the run enumerates is always in the admin listing.
        connector._listed_shared_drive_ids = {"known-drive"}

        user_dds = AsyncMock()
        user_dds.changes_list = AsyncMock(return_value={
            "changes": [{"changeType": "file", "fileId": "file-1", "removed": True}],
            "newStartPageToken": "new-tok",
        })
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=_make_record(external_record_group_id="known-drive")
        )
        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "old-tok-123456789012345"}
        )
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))

        await connector.sync_personal_drive(user, user_dds, "p1", "root-1")

        connector.data_entities_processor.delete_permission_from_record.assert_awaited_once_with(
            record_id="rec-1", user_email="u@t.com", connector_id="drive-fc-1"
        )

    @pytest.mark.asyncio
    async def test_removal_ignored_for_non_file_changes(self, connector):
        # changeType "drive" changes carry no fileId, so they must not reach the handler.
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)

        user_dds = AsyncMock()
        user_dds.changes_list = AsyncMock(return_value={
            "changes": [{"changeType": "drive", "fileId": None, "removed": True}],
            "newStartPageToken": "new-tok",
        })
        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "old-tok-123456789012345"}
        )
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))

        await connector.sync_personal_drive(user, user_dds, "p1", "root-1")

        connector.data_entities_processor.get_record_by_external_id.assert_not_awaited()
        connector.data_entities_processor.delete_permission_from_record.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_removal_still_revokes_shared_with_me_records(self, connector):
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)
        connector._synced_drive_ids = {"known-drive"}

        user_dds = AsyncMock()
        user_dds.changes_list = AsyncMock(return_value={
            "changes": [{"changeType": "file", "fileId": "file-1", "removed": True}],
            "newStartPageToken": "new-tok",
        })
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=_make_record(external_record_group_id=None)
        )
        # Only this user lost access: the owner still has the file and another synced user can open it.
        connector._owner_reports_file_gone = AsyncMock(return_value=False)
        connector._another_synced_user_can_open = AsyncMock(return_value=True)
        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "old-tok-123456789012345"}
        )
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))

        await connector.sync_personal_drive(user, user_dds, "p1", "root-1")

        connector.data_entities_processor.delete_permission_from_record.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_changes_keeps_subtree_and_drops_enumerated_drives(self, connector):
        # Sharing a folder makes its whole subtree newly visible, so changes_list
        # delivers the descendants too - but sharedWithMeTime marks only the folder
        # that was actually shared. Filtering on that field drops the contents.
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)

        shared_folder = _make_file_metadata(
            file_id="shared-folder", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value
        )
        shared_folder["driveId"] = "foreign-drive"
        shared_folder["sharedWithMeTime"] = "2025-02-01T00:00:00Z"

        descendant = _make_file_metadata(file_id="descendant")
        descendant["driveId"] = "foreign-drive"
        descendant["parents"] = ["shared-folder"]

        member_item = _make_file_metadata(file_id="member-item")
        member_item["driveId"] = "member-drive"

        user_dds = AsyncMock()
        user_dds.changes_list = AsyncMock(return_value={
            "changes": [
                {"changeType": "file", "file": shared_folder},
                {"changeType": "file", "file": descendant},
                {"changeType": "file", "file": member_item},
                {"changeType": "drive", "fileId": None, "removed": True},
            ],
            "newStartPageToken": "new-tok",
        })
        connector._apply_folder_scope_to_change = AsyncMock(side_effect=lambda m, *a: [m])
        connector._process_shared_with_me_items = AsyncMock(return_value=([], 0, 1))
        connector._process_remaining_batch_records = AsyncMock(return_value=([], 0))
        connector.drive_delta_sync_point = AsyncMock()
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "old-tok-123456789012345"}
        )

        await connector.sync_personal_drive(
            user, user_dds, "p1", "root-1", member_drive_ids={"member-drive"}
        )

        kwargs = connector._process_shared_with_me_items.await_args.kwargs
        # The descendant has no sharedWithMeTime of its own and must still come through;
        # the item in a drive we enumerate belongs to sync_shared_drives.
        assert [f["id"] for f in kwargs["items"]] == ["shared-folder", "descendant"]
        connector.data_entities_processor.delete_permission_from_record.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_membership_passed_to_personal_sync_not_stashed_globally(self, connector):
        # Membership is the only guard on the delta path, so it has to reach
        # sync_personal_drive. It must stay per-user: folding it into _synced_drive_ids
        # would let one member of a drive suppress another user's grant into it.
        user = AppUser(app_name=Connectors.GOOGLE_DRIVE, connector_id="c", source_user_id="u1",
                       email="u@t.com", full_name="U", is_active=True)

        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = AsyncMock()
            mock_client.get_client.return_value = MagicMock()
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource"
            ) as MockDDS:
                mock_dds = AsyncMock()
                mock_dds.about_get = AsyncMock(return_value={
                    "user": {"permissionId": "p1", "emailAddress": "u@t.com"}
                })
                mock_dds.files_get = AsyncMock(return_value={"id": "root-1"})
                MockDDS.return_value = mock_dds

                connector._list_user_shared_drives = AsyncMock(
                    return_value=[{"id": "member-drive"}]
                )
                connector.sync_personal_drive = AsyncMock()
                connector.sync_shared_drives = AsyncMock(return_value=set())
                connector._sweep_placeholder_records = AsyncMock()

                await connector._run_sync_with_yield(user)

        assert connector.sync_personal_drive.await_args.kwargs["member_drive_ids"] == {
            "member-drive"
        }
        assert connector._synced_drive_ids == set()
        # And the listing is reused rather than fetched twice.
        assert connector.sync_shared_drives.await_args.kwargs["user_drives"] == [
            {"id": "member-drive"}
        ]


class TestSharedFolderExpansion:
    """A shared folder arrives without its contents and must be walked explicitly."""

    @pytest.mark.asyncio
    async def test_expands_folder_subtree(self, connector):
        folder = _make_file_metadata(
            file_id="fold-1", name="fold", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value
        )
        child = _make_file_metadata(file_id="child-1")

        async def fake_children(folder_id, seen_ids, provider, *, fields, drive_scoped, walk=None):
            # The user corpus is tried first, since corpora=drive needs membership.
            assert drive_scoped is False
            yield [child]

        with patch(
            "app.connectors.sources.google.drive.team.connector.fetch_folder_children",
            fake_children,
        ):
            found = await connector._expand_shared_folders(
                [folder], {"fold-1"}, AsyncMock()
            )

        assert [f["id"] for f in found] == ["child-1"]

    @pytest.mark.asyncio
    async def test_empty_folder_is_not_retried_drive_scoped(self, connector):
        # An empty result means an empty folder. Retrying with corpora=drive would cost an
        # extra files_get plus files.list on every sync for every empty shared folder, and
        # that corpus needs a membership this path does not have anyway.
        folder = _make_file_metadata(
            file_id="fold-1", name="fold", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value
        )
        attempts = []

        async def fake_children(folder_id, seen_ids, provider, *, fields, drive_scoped, walk=None):
            attempts.append(drive_scoped)
            return
            yield  # pragma: no cover - makes this an async generator

        with patch(
            "app.connectors.sources.google.drive.team.connector.fetch_folder_children",
            fake_children,
        ):
            found = await connector._expand_shared_folders(
                [folder], {"fold-1"}, AsyncMock()
            )

        assert attempts == [False]
        assert found == []

    @pytest.mark.asyncio
    async def test_folder_gone_or_inaccessible_skips_the_folder(self, connector):
        # 403/404 means the folder was deleted or access was revoked since it was
        # listed above: there is nothing to replay, so this is safe to skip.
        folder = _make_file_metadata(
            file_id="fold-1", name="fold", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value
        )

        async def fake_children(folder_id, seen_ids, provider, *, fields, drive_scoped, walk=None):
            raise _make_http_error(HttpStatusCode.NOT_FOUND.value)
            yield  # pragma: no cover - makes this an async generator

        with patch(
            "app.connectors.sources.google.drive.team.connector.fetch_folder_children",
            fake_children,
        ):
            found = await connector._expand_shared_folders(
                [folder], {"fold-1"}, AsyncMock()
            )

        assert found == []

    @pytest.mark.asyncio
    async def test_403_with_a_known_permission_refusal_skips_the_folder(self, connector):
        # Access revoked since the folder was listed: nothing to replay, safe to skip.
        folder = _make_file_metadata(
            file_id="fold-1", name="fold", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value
        )

        async def fake_children(folder_id, seen_ids, provider, *, fields, drive_scoped, walk=None):
            http_err = _make_http_error(HttpStatusCode.FORBIDDEN.value)
            http_err.error_details = [{"reason": "insufficientFilePermissions"}]
            raise http_err
            yield  # pragma: no cover - makes this an async generator

        with patch(
            "app.connectors.sources.google.drive.team.connector.fetch_folder_children",
            fake_children,
        ):
            found = await connector._expand_shared_folders(
                [folder], {"fold-1"}, AsyncMock()
            )

        assert found == []

    @pytest.mark.asyncio
    async def test_403_without_a_known_permission_refusal_is_not_swallowed(self, connector) -> None:
        # No reason, or one Drive adds later, may be a quota limit; skipping would drop
        # this folder's descendants for good, since incremental sync never replays them.
        folder = _make_file_metadata(
            file_id="fold-1", name="fold", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value
        )

        async def fake_children(folder_id, seen_ids, provider, *, fields, drive_scoped, walk=None) -> AsyncIterator[list]:
            raise _make_http_error(HttpStatusCode.FORBIDDEN.value)
            yield  # pragma: no cover - makes this an async generator

        with patch(
            "app.connectors.sources.google.drive.team.connector.fetch_folder_children",
            fake_children,
        ):
            with pytest.raises(HttpError):
                await connector._expand_shared_folders(
                    [folder], {"fold-1"}, AsyncMock()
                )

    @pytest.mark.asyncio
    async def test_retryable_403_reason_is_not_swallowed(self, connector):
        # Drive surfaces rate limiting as a 403 with reason rateLimitExceeded /
        # userRateLimitExceeded, not a distinct status code. Treating it like a
        # permission loss would skip this folder's descendants for good, since
        # incremental sync never replays them.
        folder = _make_file_metadata(
            file_id="fold-1", name="fold", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value
        )

        async def fake_children(folder_id, seen_ids, provider, *, fields, drive_scoped, walk=None):
            http_err = _make_http_error(HttpStatusCode.FORBIDDEN.value)
            http_err.error_details = [{"reason": "rateLimitExceeded"}]
            raise http_err
            yield  # pragma: no cover - makes this an async generator

        with patch(
            "app.connectors.sources.google.drive.team.connector.fetch_folder_children",
            fake_children,
        ):
            with pytest.raises(HttpError):
                await connector._expand_shared_folders(
                    [folder], {"fold-1"}, AsyncMock()
                )

    @pytest.mark.asyncio
    async def test_unknown_listing_failure_is_not_swallowed(self, connector):
        # Anything other than a confirmed-gone folder (rate limiting, transient 5xx,
        # or an unrelated exception) must propagate so the caller does not save the
        # sync-point token, which would otherwise skip this folder's descendants
        # for good.
        folder = _make_file_metadata(
            file_id="fold-1", name="fold", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value
        )

        async def fake_children(folder_id, seen_ids, provider, *, fields, drive_scoped, walk=None):
            raise RuntimeError("no access")
            yield  # pragma: no cover - makes this an async generator

        with patch(
            "app.connectors.sources.google.drive.team.connector.fetch_folder_children",
            fake_children,
        ):
            with pytest.raises(RuntimeError):
                await connector._expand_shared_folders(
                    [folder], {"fold-1"}, AsyncMock()
                )

    @pytest.mark.asyncio
    async def test_transient_http_error_is_not_swallowed(self, connector):
        folder = _make_file_metadata(
            file_id="fold-1", name="fold", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value
        )

        async def fake_children(folder_id, seen_ids, provider, *, fields, drive_scoped, walk=None):
            raise _make_http_error(500)
            yield  # pragma: no cover - makes this an async generator

        with patch(
            "app.connectors.sources.google.drive.team.connector.fetch_folder_children",
            fake_children,
        ):
            with pytest.raises(HttpError):
                await connector._expand_shared_folders(
                    [folder], {"fold-1"}, AsyncMock()
                )

    @pytest.mark.asyncio
    async def test_non_folders_are_not_expanded(self, connector):
        plain_file = _make_file_metadata(file_id="file-1")

        def boom(*a, **kw):
            raise AssertionError("must not expand a non-folder")

        with patch(
            "app.connectors.sources.google.drive.team.connector.fetch_folder_children",
            boom,
        ):
            assert await connector._expand_shared_folders(
                [plain_file], {"file-1"}, AsyncMock()
            ) == []


class TestEmptyPermissionFallback:
    @pytest.mark.asyncio
    async def test_empty_permission_list_falls_back_to_read(self, connector):
        # A viewer on a shared drive item gets 200 with an empty list, not a 403, so the
        # insufficientFilePermissions path never fires and the record would end up with
        # no permissions at all.
        connector.drive_data_source.permissions_list = AsyncMock(
            return_value={"permissions": []}
        )

        perms, is_fallback, _ = await connector._fetch_permissions(
            "file-1", user_email="u@t.com"
        )

        assert [(p.email, p.type) for p in perms] == [("u@t.com", PermissionType.READ)]
        # is_fallback keeps permissions_changed False so a real ACL is never overwritten.
        assert is_fallback is True

    @pytest.mark.asyncio
    async def test_empty_permission_list_without_user_email_stays_empty(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(
            return_value={"permissions": []}
        )

        perms, is_fallback, _ = await connector._fetch_permissions("file-1")

        assert perms == []
        assert is_fallback is False


class TestShortcutTargetsInOtherDrives:
    @pytest.mark.asyncio
    async def test_target_in_another_synced_drive_is_left_to_that_drive(self, connector):
        """A My Drive shortcut to a shared drive folder must not file the folder under My Drive."""
        own = {"id": "mine", "name": "mine.txt"}
        target = {"id": "common", "name": "common", "driveId": "sd-1", "parents": ["sd-1"],
                  "mimeType": "application/vnd.google-apps.folder"}
        child = {"id": "readme", "name": "README.md", "driveId": "sd-1", "parents": ["common"]}
        unsynced = {"id": "other", "name": "other.txt", "driveId": "sd-unsynced"}
        connector._synced_drive_ids = {"sd-1"}
        connector._materialize_shortcuts = AsyncMock(return_value=[own, target, child, unsynced])
        connector._process_drive_item = AsyncMock(return_value=None)

        async for _ in connector._process_drive_items_generator([own], "uid", "u@t.com", "my-drive"):
            pass
        processed = [c.args[0]["id"] for c in connector._process_drive_item.await_args_list]
        assert processed == ["mine", "other"]

        connector._process_drive_item.reset_mock()
        async for _ in connector._process_drive_items_generator(
            [target], "uid", "u@t.com", "sd-1", is_shared_drive=True
        ):
            pass
        processed = [c.args[0]["id"] for c in connector._process_drive_item.await_args_list]
        assert processed == ["mine", "common", "readme", "other"]


class TestPlacementByOwnership:
    @pytest.mark.asyncio
    async def test_item_owned_by_someone_else_goes_to_shared_with_me_even_when_not_shared(self, connector: GoogleDriveTeamConnector) -> None:
        # Drive reports shared=false for an item nested in a shared folder.
        meta = _make_file_metadata(shared=False, owners=[{"emailAddress": "owner@t.com"}])
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")

        assert result.record.external_record_group_id is None
        assert result.record.shared_with_me_record_group_ids == ["0S:u@t.com"]

    @pytest.mark.asyncio
    async def test_owned_item_stays_in_my_drive_whatever_the_email_case(self, connector: GoogleDriveTeamConnector) -> None:
        meta = _make_file_metadata(shared=True, owners=[{"emailAddress": "U@T.com"}])
        connector._fetch_permissions = AsyncMock(return_value=([], False, []))

        result = await connector._process_drive_item(meta, "uid", "u@t.com", "d1")

        assert result.record.external_record_group_id == "d1"
        assert result.record.shared_with_me_record_group_ids == []


def _drive_perm(perm_id: str, email: str, *, inherited: bool, role: str = "reader") -> dict:
    return {
        "id": perm_id, "type": "user", "role": role, "emailAddress": email,
        "permissionDetails": [{"permissionType": "file", "role": role, "inherited": inherited}],
    }


class TestInheritedFileGrants:
    def test_inherited_file_entry_is_not_direct(self) -> None:
        assert permission_is_direct(_drive_perm("p", "a@t.com", inherited=True)) is False
        assert permission_is_direct(_drive_perm("p", "a@t.com", inherited=False)) is True
        assert permission_is_direct({"id": "p", "type": "user"}) is None

    @pytest.mark.asyncio
    async def test_limited_access_child_drops_parent_folder_sharees(self, connector: GoogleDriveTeamConnector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            _drive_perm("p1", "parent-sharee@t.com", inherited=True),
            _drive_perm("p2", "direct@t.com", inherited=False),
        ]})
        connector.synced_user_emails = {"parent-sharee@t.com", "direct@t.com"}

        perms, is_fallback, individually_shared = await connector._fetch_permissions(
            "file-1", inherited_permissions_disabled=True
        )

        assert [p.email for p in perms] == ["direct@t.com"]
        assert is_fallback is False
        assert individually_shared == ["direct@t.com"]

    @pytest.mark.asyncio
    async def test_item_from_an_unsynced_drive_keeps_its_members(self, connector: GoogleDriveTeamConnector) -> None:
        """No record group stands for the drive, so its members have nothing to inherit from."""
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "m1", "type": "user", "role": "organizer", "emailAddress": "manager@t.com",
             "permissionDetails": [{"permissionType": "member", "role": "organizer", "inherited": True}]},
            _drive_perm("p2", "direct@t.com", inherited=False, role="writer"),
        ]})
        meta = _make_file_metadata(parents=["sd-unsynced"])
        meta["driveId"] = "sd-unsynced"
        meta["capabilities"] = {"canShare": True}  # a reader who can list its sharing

        result = await connector._process_drive_item(
            meta, "uid", "direct@t.com", "root-1", force_shared_with_me=True
        )

        assert result.record.external_record_group_id is None
        assert {(p.email, p.type) for p in result.new_permissions} == {
            ("manager@t.com", PermissionType.OWNER),
            ("direct@t.com", PermissionType.WRITE),
        }
        assert result.record.inherit_permissions is False
        assert result.permissions_changed is True

    @pytest.mark.asyncio
    async def test_item_filed_in_its_drive_stores_only_direct_grants(self, connector: GoogleDriveTeamConnector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "m1", "type": "user", "role": "organizer", "emailAddress": "manager@t.com",
             "permissionDetails": [{"permissionType": "member", "role": "organizer", "inherited": True}]},
            _drive_perm("p2", "direct@t.com", inherited=False, role="writer"),
        ]})
        meta = _make_file_metadata(parents=["sd-1"])
        meta["driveId"] = "sd-1"
        meta["capabilities"] = {"canShare": True}  # a reader who can list its sharing

        result = await connector._process_drive_item(meta, "uid", "direct@t.com", "sd-1", is_shared_drive=True)

        assert [p.email for p in result.new_permissions] == ["direct@t.com"]
        assert result.record.inherit_permissions is True

    @pytest.mark.asyncio
    async def test_limited_access_item_from_an_unsynced_drive_still_drops_parent_folder_sharees(
        self, connector: GoogleDriveTeamConnector
    ) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            _drive_perm("p1", "parent-sharee@t.com", inherited=True),
            _drive_perm("p2", "direct@t.com", inherited=False),
        ]})

        perms, _, _ = await connector._fetch_permissions(
            "file-1", inherited_permissions_disabled=True, inherits_from_drive=False
        )

        assert [p.email for p in perms] == ["direct@t.com"]


class TestAnyoneLinkKeepsTheReadList:
    @pytest.mark.asyncio
    async def test_unlisted_syncing_user_is_added_to_the_read_list(self, connector: GoogleDriveTeamConnector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "m1", "type": "group", "role": "writer", "emailAddress": "team@t.com",
             "permissionDetails": [{"permissionType": "member", "role": "writer", "inherited": True}]},
            {"id": "anyoneWithLink", "type": "anyone", "role": "reader"},
        ]})

        perms, is_fallback, _ = await connector._fetch_permissions("file-1", user_email="u@t.com")

        assert is_fallback is False
        assert perms.saw_permission_details is True
        assert [(p.email, p.type) for p in perms if p.entity_type == EntityType.USER] == [
            ("u@t.com", PermissionType.READ)
        ]

    @pytest.mark.asyncio
    async def test_listed_user_with_other_case_gets_no_duplicate_grant(self, connector: GoogleDriveTeamConnector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "u1", "type": "user", "role": "writer", "emailAddress": "U@T.com"},
            {"id": "anyoneWithLink", "type": "anyone", "role": "reader"},
        ]})

        perms, is_fallback, _ = await connector._fetch_permissions("file-1", user_email="u@t.com")

        assert is_fallback is False
        assert [(p.email, p.type) for p in perms] == [("U@T.com", PermissionType.WRITE)]

    @pytest.mark.asyncio
    async def test_new_shared_drive_record_keeps_its_inheritance(self, connector: GoogleDriveTeamConnector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "m1", "type": "group", "role": "writer", "emailAddress": "team@t.com",
             "permissionDetails": [{"permissionType": "member", "role": "writer", "inherited": True}]},
            {"id": "anyoneWithLink", "type": "anyone", "role": "reader"},
        ]})
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=False)
        # u@t.com is not a member of sd-1, so the link share gives them a grant of their own.
        connector._drive_member_email_list = AsyncMock(return_value=[])
        connector._admin_sees_drive = AsyncMock(return_value=True)  # sd-1 is this Workspace's
        meta = _make_file_metadata()
        meta["driveId"], meta["parents"] = "sd-1", ["sd-1"]  # shown at the drive's root
        meta["capabilities"] = {"canShare": True}  # a reader who can list its sharing

        result = await connector._process_drive_item(meta, "", "u@t.com", "sd-1", is_shared_drive=True)

        assert result.record.inherit_permissions is True
        assert result.permissions_changed is True
        assert any(p.email == "u@t.com" for p in result.new_permissions)
        connector.data_entities_processor.inheritance_when_unreadable.assert_not_awaited()
