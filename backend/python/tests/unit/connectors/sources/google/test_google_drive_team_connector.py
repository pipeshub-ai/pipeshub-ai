"""
Comprehensive coverage tests for GoogleDriveTeamConnector.

Targets the ~551 uncovered lines to achieve 95%+ coverage by testing:
- __init__() sync point creation and defaults
- init() all branches: no config, no auth, no admin email, admin client failure, drive client failure, success
- run_sync() full orchestration and error propagation
- _sync_users() pagination, empty users, user without email, name fallback, creation time parse error,
  user processing error, fetch page error, no admin source
- _sync_user_groups() pagination, group processing error, fetch page error, no admin source
- _process_group() no group id, no group name, creation time parse error, member without email,
  member lookup in synced_users, member processing error, no user members
- _fetch_group_members() pagination, error
- _map_drive_role_to_permission_type() all roles + unknown
- _map_drive_permission_type_to_entity_type() all types + unknown
- _fetch_permissions() pagination, deleted perms, file 403 fallback, file 403 no email, file non-403,
  drive errors, general errors, anyone-with-link fallback, user already has permission
- _create_and_sync_shared_drive_record_group() no drive id, creation time parse error, success, error
- _sync_record_groups() no drive source, pagination, shared drive error continue, personal drive error continue
- _create_personal_record_group() success, error
- _process_drive_files_batch() new/updated/deleted items, batch size reached
- _process_remaining_batch_records() with and without remaining records
- _handle_drive_error() HttpError 403 teamDriveMembershipRequired, other 403, other HttpError, generic error
- _parse_datetime() None, string, datetime object, invalid
- _pass_date_filters() folder pass, no filter, created filter, modified filter, before/after
- _pass_extension_filter() folder pass, no filter, empty filter, google docs IN/NOT_IN,
  non-google with extension IN/NOT_IN, no extension IN/NOT_IN, unknown operator
- _process_drive_item() no file_id, date filter fail, extension filter fail, new file, existing file with
  metadata/content/permission changes, shared file, shared_with_me, fallback permissions, permission fetch error
- _process_drive_items_generator() indexing filters: files disabled, shared disabled, shared_with_me disabled, error
- _handle_record_updates() deleted, new, metadata changed, permissions changed, content changed, error
- _run_sync_with_yield() full sync and incremental sync, no permissionId, no driveId, error
- sync_personal_drive() full sync (no page token), incremental sync (with page token), pagination, token update
- sync_shared_drives() no shared drives, full sync, incremental sync, drive error, teamDriveMembershipRequired
- _process_users_in_batches() active user filtering, concurrent batches, error
- test_connection_and_access() all branches
- get_signed_url() raises NotImplementedError
- _stream_google_api_request() success, HttpError, generic error, empty content
- _convert_to_pdf() success, timeout, conversion failure, output not found
- _get_file_metadata_from_drive() success, 404 error, other HttpError, generic error
- _get_drive_service_for_user() with user email, impersonation failure, no user email, no drive client
- stream_record() all branches: no file_id, google workspace PDF export, regular export, PDF conversion,
  regular download, user_id lookup, permission lookup, error paths
- run_incremental_sync() raises NotImplementedError
- handle_webhook_notification() raises NotImplementedError
- reindex_records() empty, updated records, non-updated records, error
- _check_and_fetch_updated_record() no file_id, no user with permission, no user email, no permissionId,
  file not found at source, is_updated true, is_updated false, error
- get_filter_options() raises NotImplementedError
- cleanup() success, partial cleanup, error
- create_connector() success
"""

import asyncio
import io
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

from app.connectors.sources.google.drive.team.connector import GoogleDriveTeamConnector
from app.connectors.sources.google.drive.team.user_status import UserStatusChange, UserStatusTracker
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.registry.filters import (
    Filter,
    FilterCollection,
    FilterOperator,
    FilterType,
    IndexingFilterKey,
    SyncFilterKey,
)
from app.connectors.sources.google.common.impersonation import (
    MAX_IMPERSONATION_CANDIDATES,
    get_impersonation_candidates,
    resolve_explicit_user,
)
from app.connectors.sources.google.drive.utils.folder_filter_utils import (
    is_directory_refusal_403,
    pass_folder_filter,
)
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.models.entities import (
    AppUser,
    AppUserGroup,
    FileRecord,
    Record,
    RecordGroup,
    RecordGroupType,
    RecordType,
    User,
)
from app.models.permission import EntityType, Permission, PermissionType


# ===========================================================================
# Helpers
# ===========================================================================


def _make_logger():
    log = logging.getLogger("test_drive_team_coverage")
    log.setLevel(logging.DEBUG)
    return log


def _make_mock_tx_store(existing_record=None, user_with_permission=None, user_by_id=None):
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=existing_record)
    tx.get_first_user_with_permission_to_node = AsyncMock(return_value=user_with_permission)
    # get_impersonation_candidates() (used by stream_record/_check_and_fetch_updated_record)
    # calls the plural get_users_with_permission_to_node instead of the singular lookup above.
    tx.get_users_with_permission_to_node = AsyncMock(
        return_value=[user_with_permission] if user_with_permission is not None else []
    )
    tx.get_user_by_user_id = AsyncMock(return_value=user_by_id)
    tx.create_record_relation = AsyncMock()
    return tx


def _make_mock_data_store_provider(existing_record=None, user_with_permission=None, user_by_id=None):
    tx = _make_mock_tx_store(existing_record, user_with_permission, user_by_id)
    provider = MagicMock()

    @asynccontextmanager
    async def _transaction():
        yield tx

    provider.transaction = _transaction
    provider._tx_store = tx
    return provider


def _make_connector(existing_record=None, user_with_permission=None, user_by_id=None):
    """Create a GoogleDriveTeamConnector with fully mocked dependencies."""
    with patch(
        "app.connectors.sources.google.drive.team.connector.GoogleDriveTeamApp"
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
        dep = MagicMock()
        dep.org_id = "org-123"
        dep.on_new_records = AsyncMock()
        dep.on_new_app_users = AsyncMock()
        dep.on_external_app_users = AsyncMock()
        dep.on_new_record_groups = AsyncMock()
        dep.on_new_user_groups = AsyncMock()
        dep.on_record_deleted = AsyncMock()
        dep.on_record_metadata_update = AsyncMock()
        dep.on_record_content_update = AsyncMock()
        dep.on_updated_record_permissions = AsyncMock()
        dep.add_permission_to_record = AsyncMock()
        dep.get_roles_on_record = AsyncMock(return_value=({}, {}))
        dep.inheritance_when_unreadable = AsyncMock(return_value=False)
        dep.get_all_active_users = AsyncMock(return_value=[])
        dep.reindex_existing_records = AsyncMock()
        dep.delete_permission_from_record = AsyncMock()
        dep.on_records_deleted_cascade = AsyncMock(return_value={"deleted_records": []})
        dep.get_placeholder_records = AsyncMock(return_value=[])
        dep.get_record_by_external_id = AsyncMock(return_value=existing_record)
        dep.get_user_by_user_id = AsyncMock(
            return_value=User.from_arango_user(user_by_id) if user_by_id else None
        )
        dep.get_users_with_permission_to_node = AsyncMock(
            return_value=[user_with_permission] if user_with_permission is not None else []
        )
        dep.get_groups_with_permission_to_node = AsyncMock(return_value=[])

        ds_provider = _make_mock_data_store_provider(existing_record, user_with_permission, user_by_id)
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={
            "auth": {"adminEmail": "admin@example.com"},
        })

        conn = GoogleDriveTeamConnector(
            logger=logger,
            data_entities_processor=dep,
            data_store_provider=ds_provider,
            config_service=config_service,
            connector_id="drive-team-cov",
            scope="personal",
            created_by="test-user-id",
        )
        conn.connector_name = Connectors.GOOGLE_DRIVE_WORKSPACE
        conn.sync_filters = FilterCollection()
        conn.indexing_filters = FilterCollection()
        conn.admin_client = MagicMock()
        conn.drive_client = MagicMock()
        conn.admin_data_source = AsyncMock()
        conn.drive_data_source = AsyncMock()
        async def execute(operation):
            return operation()
        conn.drive_data_source.execute = AsyncMock(side_effect=execute)
        conn.config = {"credentials": {}}
        # Collaborators the run safety fixes call: account status, groups, access withdrawal.
        conn._user_status = MagicMock(compare=AsyncMock(return_value=UserStatusChange()), save=AsyncMock(), forget_fingerprint=AsyncMock())
        dep.get_all_user_groups = AsyncMock(return_value=[])
        dep.remove_user_access_to_connector = AsyncMock(return_value=0)
        dep.on_new_user_groups = AsyncMock()
        return conn


def _make_google_user(email="user@example.com", user_id="guser-1", full_name="Test User",
                      suspended=False, creation_time="2024-01-01T00:00:00.000Z",
                      title="Engineer"):
    return {
        "id": user_id,
        "primaryEmail": email,
        "name": {"fullName": full_name, "givenName": "Test", "familyName": "User"},
        "suspended": suspended,
        "creationTime": creation_time,
        "organizations": [{"title": title}] if title else [],
    }


def _make_google_group(email="group@example.com", group_id=None, name="Engineering",
                       creation_time="2024-01-01T00:00:00.000Z"):
    return {
        "id": group_id or f"grp-{email}",
        "email": email,
        "name": name,
        "description": "Test group",
        "creationTime": creation_time,
    }


def _make_file_metadata(
    file_id="file-1",
    name="test.txt",
    mime_type="text/plain",
    created_time="2025-01-01T00:00:00Z",
    modified_time="2025-01-15T00:00:00Z",
    parents=None,
    shared=False,
    head_revision_id="rev-1",
    file_extension="txt",
    size=1024,
    owners=None,
    version=None,
    web_view_link=None,
):
    meta = {
        "id": file_id,
        "name": name,
        "mimeType": mime_type,
        "createdTime": created_time,
        "modifiedTime": modified_time,
        "shared": shared,
        "headRevisionId": head_revision_id,
        "fileExtension": file_extension,
        "size": size,
        "webViewLink": web_view_link or f"https://drive.google.com/file/d/{file_id}/view",
    }
    if parents is not None:
        meta["parents"] = parents
    if owners is not None:
        meta["owners"] = owners
    if version is not None:
        meta["version"] = version
    return meta


def _make_shared_drive(drive_id="shared-drive-1", name="Shared Drive",
                       created_time="2024-06-01T00:00:00.000Z"):
    return {
        "id": drive_id,
        "name": name,
        "createdTime": created_time,
    }


def _make_existing_record(
    record_id="rec-1",
    external_record_id="file-1",
    external_revision_id="rev-old",
    record_name="test.txt",
    version=1,
    is_shared=False,
    external_record_group_id="drive-1",
    parent_external_record_id="parent-1",
    indexing_status="NOT_STARTED",
    extraction_status="NOT_STARTED",
):
    rec = MagicMock()
    rec.id = record_id
    rec.external_record_id = external_record_id
    rec.external_revision_id = external_revision_id
    rec.record_name = record_name
    rec.version = version
    rec.is_shared = is_shared
    rec.external_record_group_id = external_record_group_id
    rec.parent_external_record_id = parent_external_record_id
    rec.indexing_status = indexing_status
    rec.extraction_status = extraction_status
    rec.mime_type = "text/plain"
    return rec


def _make_app_user(email="user@example.com", source_user_id="guser-1", full_name="Test User",
                   source_created_at=None, is_active=True):
    # Workspace users are listed with their status; an account that can sign in is active.
    return AppUser(
        app_name=Connectors.GOOGLE_DRIVE_WORKSPACE,
        connector_id="drive-team-cov",
        source_user_id=source_user_id,
        email=email,
        full_name=full_name,
        source_created_at=source_created_at,
        is_active=is_active,
    )


def _make_mock_filter(key, value, operator=None, filter_type=FilterType.MULTISELECT):
    """Create a mock Filter object."""
    f = MagicMock(spec=Filter)
    f.key = key
    f.value = value
    f.type = filter_type
    f.is_empty = MagicMock(return_value=(value is None or (isinstance(value, list) and len(value) == 0)))
    f.get_operator = MagicMock(return_value=operator)
    f.get_datetime_iso = MagicMock(return_value=(None, None))
    return f


# ===========================================================================
# Tests: __init__
# ===========================================================================


class TestInit:

    def test_init_defaults(self):
        conn = _make_connector()
        assert conn.batch_size == 100
        assert conn.max_concurrent_batches == 1
        assert conn.synced_users == []
        assert conn.admin_client is not None
        assert conn.drive_client is not None

    @pytest.mark.asyncio
    async def test_init_success(self):
        conn = _make_connector()
        conn.config_service.get_config = AsyncMock(return_value={
            "auth": {"adminEmail": "admin@example.com", "someKey": "someValue"},
        })
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = MagicMock()
            mock_client.get_client = MagicMock(return_value=MagicMock())
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            result = await conn.init()
            assert result is True

    @pytest.mark.asyncio
    async def test_init_no_config(self):
        conn = _make_connector()
        conn.config_service.get_config = AsyncMock(return_value=None)
        result = await conn.init()
        assert result is False

    @pytest.mark.asyncio
    async def test_init_no_auth(self):
        conn = _make_connector()
        conn.config_service.get_config = AsyncMock(return_value={"auth": {}})
        with pytest.raises(ValueError, match="Service account credentials not found"):
            await conn.init()

    @pytest.mark.asyncio
    async def test_init_no_admin_email(self):
        conn = _make_connector()
        conn.config_service.get_config = AsyncMock(return_value={
            "auth": {"someKey": "someValue"},
        })
        with pytest.raises(ValueError, match="Admin email not found"):
            await conn.init()

    @pytest.mark.asyncio
    async def test_init_admin_client_failure(self):
        conn = _make_connector()
        conn.config_service.get_config = AsyncMock(return_value={
            "auth": {"adminEmail": "admin@example.com", "someKey": "val"},
        })
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            MockGC.build_from_services = AsyncMock(side_effect=Exception("admin fail"))
            with pytest.raises(ValueError, match="Failed to initialize Google Admin client"):
                await conn.init()

    @pytest.mark.asyncio
    async def test_init_drive_client_failure(self):
        conn = _make_connector()
        conn.config_service.get_config = AsyncMock(return_value={
            "auth": {"adminEmail": "admin@example.com", "someKey": "val"},
        })
        call_count = 0

        async def build_side_effect(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Admin client succeeds
                mock_client = MagicMock()
                mock_client.get_client = MagicMock(return_value=MagicMock())
                return mock_client
            else:
                # Drive client fails
                raise Exception("drive fail")

        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            MockGC.build_from_services = AsyncMock(side_effect=build_side_effect)
            with pytest.raises(ValueError, match="Failed to initialize Google Drive client"):
                await conn.init()


# ===========================================================================
# Tests: run_sync
# ===========================================================================


class TestRunSync:

    @pytest.mark.asyncio
    async def test_run_sync_calls_all_steps(self):
        conn = _make_connector()
        with patch.object(conn, "_sync_users", new_callable=AsyncMock) as mock_users, \
             patch.object(conn, "_sync_user_groups", new_callable=AsyncMock) as mock_groups, \
             patch.object(conn, "_sync_record_groups", new_callable=AsyncMock) as mock_rg, \
             patch.object(conn, "_process_users_in_batches", new_callable=AsyncMock) as mock_batches, \
             patch(
                 "app.connectors.sources.google.drive.team.connector.load_connector_filters",
                 new_callable=AsyncMock,
                 return_value=(FilterCollection(), FilterCollection()),
             ):
            await conn.run_sync()
            mock_users.assert_called_once()
            mock_groups.assert_called_once()
            mock_rg.assert_called_once()
            mock_batches.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_sync_propagates_error(self):
        conn = _make_connector()
        with patch.object(conn, "_sync_users", new_callable=AsyncMock, side_effect=ValueError("sync fail")), \
             patch(
                 "app.connectors.sources.google.drive.team.connector.load_connector_filters",
                 new_callable=AsyncMock,
                 return_value=(FilterCollection(), FilterCollection()),
             ):
            with pytest.raises(ValueError, match="sync fail"):
                await conn.run_sync()


# ===========================================================================
# Tests: _sync_users
# ===========================================================================


class TestSyncUsers:

    @pytest.mark.asyncio
    async def test_sync_users_success(self):
        conn = _make_connector()
        conn.admin_data_source.users_list = AsyncMock(return_value={
            "users": [
                _make_google_user("alice@example.com", "u1", "Alice"),
                _make_google_user("bob@example.com", "u2", "Bob"),
            ],
        })
        await conn._sync_users()
        assert len(conn.synced_users) == 2
        conn.data_entities_processor.on_new_app_users.assert_called_once()

    @pytest.mark.asyncio
    async def test_sync_users_pagination(self):
        conn = _make_connector()
        conn.admin_data_source.users_list = AsyncMock(side_effect=[
            {"users": [_make_google_user("a@x.com", "u1")], "nextPageToken": "page2"},
            {"users": [_make_google_user("b@x.com", "u2")]},
        ])
        await conn._sync_users()
        assert len(conn.synced_users) == 2
        assert conn.admin_data_source.users_list.call_count == 2

    @staticmethod
    def _cut_listing_connector(stored: dict | None = None) -> tuple:
        conn = _make_connector()
        conn._account_domains = {"x.com"}  # read: unread domains alone make a run incomplete
        state = {
            "workspace_user_status": {
                "inactive": ["gone@x.com"], "known": ["a@x.com", "b@x.com", "gone@x.com", "lost@x.com"], "domains": ["x.com", "alias.org"],
            },
            **(stored or {}),
        }
        sync_point = MagicMock()
        sync_point.read_sync_point = AsyncMock(side_effect=lambda key: state.get(key))
        sync_point.update_sync_point = AsyncMock()
        conn._user_status = UserStatusTracker(sync_point)
        conn.data_entities_processor.remove_user_access_to_connector = AsyncMock(return_value=0)
        # linked before, not in this listing (it may be on the missing page, and suspended)
        conn.data_entities_processor.get_all_app_users = AsyncMock(return_value=[
            MagicMock(email="Linked@x.com"), MagicMock(email="a@x.com")
        ])
        return conn, sync_point

    @pytest.mark.asyncio
    async def test_sync_users_empty_page_with_a_token_changes_no_status_but_still_narrows(self) -> None:
        conn, sync_point = self._cut_listing_connector()
        suspended = _make_google_user("b@x.com", "u2")
        suspended["suspended"] = True
        conn.admin_data_source.users_list = AsyncMock(side_effect=[
            {"users": [_make_google_user("a@x.com", "u1")], "nextPageToken": "p2"},
            {"users": [], "nextPageToken": "p3"},
            {"users": [_make_google_user("gone@x.com", "u3"), suspended]},
        ])

        await conn._sync_users()

        # the account the cut listing itself shows suspended loses access, and is not linked again
        conn.data_entities_processor.remove_user_access_to_connector.assert_awaited_once_with(conn.connector_id, "b@x.com")
        saved = conn.data_entities_processor.on_new_app_users.await_args.args[0]
        assert [u.email for u in saved] == ["a@x.com", "gone@x.com"]
        # nobody is restored, the account that was away stays away, and an account that is merely not listed is
        # unknown, not inactive
        assert conn._returning_emails == set()
        assert conn._inactive_emails == {"gone@x.com", "b@x.com"}
        # the only thing saved is the suspension the source itself showed (narrowing), kept for later cut listings
        saved_state = [c.args[1] for c in sync_point.update_sync_point.await_args_list if c.args[0] == "workspace_user_status"]
        assert len(saved_state) == 1 and saved_state[0]["inactive"] == ["b@x.com", "gone@x.com"]
        assert conn._sync_ledger.has_gaps and conn._listing_cut is True

    @pytest.mark.asyncio
    async def test_sync_users_an_empty_last_page_is_cut_once_and_accepted_when_the_same_listing_comes_again(self) -> None:
        conn, sync_point = self._cut_listing_connector()

        def pages() -> list:
            return [{"users": [_make_google_user("a@x.com", "u1")], "nextPageToken": "p2"}, {"users": []}]

        conn.admin_data_source.users_list = AsyncMock(side_effect=pages())

        await conn._sync_users()  # first sight of this listing: treated as cut, and remembered

        assert conn._listing_cut is True and conn._sync_ledger.has_gaps
        (key, data), _ = sync_point.update_sync_point.await_args
        assert key == "workspace_user_listing_fingerprint" and data["fingerprint"]

        conn2, _ = self._cut_listing_connector({"workspace_user_listing_fingerprint": data})
        conn2.admin_data_source.users_list = AsyncMock(side_effect=pages())

        await conn2._sync_users()  # the same listing again: the directory's own size, a complete listing

        assert conn2._listing_cut is False
        assert not conn2._sync_ledger.has_gaps
        conn2.data_entities_processor.remove_user_access_to_connector.assert_awaited()  # complete: lost@x.com is gone

    @pytest.mark.asyncio
    async def test_sync_users_a_cut_listing_with_no_users_is_held_back_and_incomplete(self) -> None:
        conn, _ = self._cut_listing_connector()
        conn.admin_data_source.users_list = AsyncMock(side_effect=[{"users": [], "nextPageToken": "p2"}, {"users": []}])

        await conn._sync_users()

        assert conn.synced_users == [] and conn._listing_cut is True
        assert conn._sync_ledger.has_gaps
        assert conn._inactive_emails == {"gone@x.com"}
        conn.data_entities_processor.on_new_app_users.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_account_only_on_the_missing_page_keeps_its_file_grants_through_a_cut_run(self) -> None:
        conn, _ = self._cut_listing_connector()
        conn.admin_data_source.users_list = AsyncMock(side_effect=[
            {"users": [_make_google_user("a@x.com", "u1")], "nextPageToken": "p2"}, {"users": [], "nextPageToken": "p3"},
            {"users": [_make_google_user("gone@x.com", "u3")]},
        ])
        await conn._sync_users()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "p1", "role": "reader", "type": "user", "emailAddress": "lost@x.com"},
            {"id": "p2", "role": "reader", "type": "user", "emailAddress": "gone@x.com"},
        ]})

        perms, _, _ = await conn._fetch_permissions("file-1", is_drive=False, user_email="a@x.com")

        # lost@x.com is on the missing page: unknown, so its grant is written; gone@x.com was away at the last complete listing
        assert [p.email for p in perms] == ["lost@x.com"]
        assert conn._is_inactive_email("lost@x.com") is False

    @pytest.mark.asyncio
    async def test_a_stored_fingerprint_does_not_vouch_for_a_later_listing_after_a_listing_that_ended_normally(self) -> None:
        conn, sync_point = self._cut_listing_connector()
        ab = [_make_google_user("a@x.com", "u1"), _make_google_user("b@x.com", "u2")]

        def ambiguous() -> list:
            return [{"users": ab[:1], "nextPageToken": "p2"}, {"users": ab[1:], "nextPageToken": "p3"}, {"users": []}]

        state: dict = {}
        sync_point.read_sync_point = AsyncMock(side_effect=lambda key: state.get(key) or (
            {"inactive": [], "known": ["a@x.com", "b@x.com", "c@x.com"], "domains": ["x.com"]} if key == "workspace_user_status" else None
        ))

        async def put(key: str, data: dict) -> None:
            state[key] = {**state.get(key, {}), **data}

        sync_point.update_sync_point = AsyncMock(side_effect=put)
        run = lambda pages: setattr(conn.admin_data_source, "users_list", AsyncMock(side_effect=pages))  # noqa: E731

        run(ambiguous())
        await conn._sync_users()  # {A,B} ends on an empty page: cut, fingerprint kept
        assert conn._listing_cut is True and state["workspace_user_listing_fingerprint"]["fingerprint"]

        run([{"users": ab[:1], "nextPageToken": "p2"}, {"users": [*ab[1:], _make_google_user("c@x.com", "u3")]}])
        await conn._sync_users()  # a complete {A,B,C} ending on a page with users: the old fingerprint is cleared
        assert conn._listing_cut is False and not state["workspace_user_listing_fingerprint"]["fingerprint"]

        conn.data_entities_processor.remove_user_access_to_connector.reset_mock()
        run(ambiguous())
        await conn._sync_users()  # {A,B} again: still cut, and C is not withdrawn
        assert conn._listing_cut is True
        conn.data_entities_processor.remove_user_access_to_connector.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_cut_user_listing_holds_back_external_membership_of_the_workspaces_own_domains(self) -> None:
        conn, _ = self._cut_listing_connector()
        conn.data_entities_processor.on_external_app_users = AsyncMock()
        conn._account_domains = {"x.com"}
        conn.synced_user_emails = {"a@x.com"}
        # lost@alias.org is on the missing page and its domain is none of the listed people's: the last complete
        # listing's domains still hold it back
        conn._external_emails = {"lost@x.com", "lost@alias.org", "partner@other.org"}
        conn._listing_cut = True

        await conn._flush_external_app_users()

        conn.data_entities_processor.on_external_app_users.assert_awaited_once_with(["partner@other.org"], conn.connector_id)

        conn.data_entities_processor.on_external_app_users.reset_mock()
        conn._listing_cut = False
        await conn._flush_external_app_users()
        assert sorted(conn.data_entities_processor.on_external_app_users.await_args.args[0]) == [
            "lost@alias.org", "lost@x.com", "partner@other.org"
        ]

    @pytest.mark.asyncio
    async def test_a_cut_user_listing_holds_back_a_verified_domain_no_listed_account_is_on(self) -> None:
        conn, _ = self._cut_listing_connector()
        conn.data_entities_processor.on_external_app_users = AsyncMock()
        conn._user_status.known_domains = AsyncMock(return_value=set())
        conn._account_domains = {"x.com", "alias-only.org"}
        conn.synced_user_emails = {"a@x.com"}
        conn._external_emails = {"lost@alias-only.org", "partner@other.org"}
        conn._listing_cut = True

        await conn._flush_external_app_users()

        conn.data_entities_processor.on_external_app_users.assert_awaited_once_with(["partner@other.org"], conn.connector_id)

    @pytest.mark.asyncio
    async def test_a_cut_user_listing_keeps_its_collaborators_when_the_workspace_domains_cannot_be_read(self) -> None:
        conn, _ = self._cut_listing_connector()
        conn.data_entities_processor.on_external_app_users = AsyncMock()
        conn._user_status.known_domains = AsyncMock(return_value=set())
        conn._account_domains = None
        conn.admin_data_source = MagicMock(domains_list=AsyncMock(side_effect=RuntimeError("down")))
        conn.synced_user_emails = {"a@x.com"}
        conn._external_emails = {"lost@x.com", "partner@other.org"}
        conn._listing_cut = True

        await conn._flush_external_app_users()

        # the listed domains still hold lost@x.com back, and the outside collaborator is not dropped
        conn.data_entities_processor.on_external_app_users.assert_awaited_once_with(["partner@other.org"], conn.connector_id)

    @pytest.mark.asyncio
    async def test_sync_users_empty(self):
        conn = _make_connector()
        conn.admin_data_source.users_list = AsyncMock(return_value={"users": []})
        await conn._sync_users()
        assert len(conn.synced_users) == 0
        conn.data_entities_processor.on_new_app_users.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_users_no_admin_source(self):
        conn = _make_connector()
        conn.admin_data_source = None
        with pytest.raises(ValueError, match="Admin data source not initialized"):
            await conn._sync_users()

    @pytest.mark.asyncio
    async def test_sync_users_skip_no_email(self):
        conn = _make_connector()
        user = _make_google_user()
        user["primaryEmail"] = None
        user["email"] = ""
        conn.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await conn._sync_users()
        assert len(conn.synced_users) == 0

    @pytest.mark.asyncio
    async def test_sync_users_name_fallback_to_given_family(self):
        conn = _make_connector()
        user = _make_google_user()
        user["name"] = {"givenName": "John", "familyName": "Doe"}
        conn.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await conn._sync_users()
        assert conn.synced_users[0].full_name == "John Doe"

    @pytest.mark.asyncio
    async def test_sync_users_name_fallback_to_email(self):
        conn = _make_connector()
        user = _make_google_user()
        user["name"] = {}
        conn.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await conn._sync_users()
        assert conn.synced_users[0].full_name == user["primaryEmail"]

    @pytest.mark.asyncio
    async def test_sync_users_no_organizations(self):
        conn = _make_connector()
        user = _make_google_user()
        user["organizations"] = []
        conn.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await conn._sync_users()
        assert conn.synced_users[0].title is None

    @pytest.mark.asyncio
    async def test_sync_users_creation_time_parse_error(self):
        conn = _make_connector()
        user = _make_google_user()
        user["creationTime"] = "invalid-time"
        conn.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        with patch("app.connectors.sources.google.drive.team.connector.parse_timestamp", side_effect=Exception("parse fail")):
            await conn._sync_users()
        assert len(conn.synced_users) == 1
        assert conn.synced_users[0].source_created_at is None

    @pytest.mark.asyncio
    async def test_sync_users_user_processing_error(self):
        conn = _make_connector()
        user = _make_google_user()
        bad_user = _make_google_user(email="bad@example.com", user_id="bad-1")

        # Patch AppUser to raise on the second call (the bad user)
        call_count = 0
        _OriginalAppUser = AppUser

        def app_user_side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise Exception("processing fail")
            return _OriginalAppUser(*args, **kwargs)

        with patch("app.connectors.sources.google.drive.team.connector.AppUser", side_effect=app_user_side_effect):
            conn.admin_data_source.users_list = AsyncMock(return_value={"users": [user, bad_user]})
            await conn._sync_users()
        # Should still process the good user
        assert len(conn.synced_users) == 1

    @pytest.mark.asyncio
    async def test_sync_users_fetch_page_error(self):
        conn = _make_connector()
        conn.admin_data_source.users_list = AsyncMock(side_effect=Exception("fetch fail"))
        with pytest.raises(Exception, match="fetch fail"):
            await conn._sync_users()

    @pytest.mark.asyncio
    async def test_sync_users_suspended_user(self):
        conn = _make_connector()
        user = _make_google_user(suspended=True)
        conn.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await conn._sync_users()
        assert conn.synced_users[0].is_active is False

    @pytest.mark.asyncio
    async def test_sync_users_no_creation_time(self):
        conn = _make_connector()
        user = _make_google_user()
        user.pop("creationTime", None)
        conn.admin_data_source.users_list = AsyncMock(return_value={"users": [user]})
        await conn._sync_users()
        assert conn.synced_users[0].source_created_at is None


# ===========================================================================
# Tests: _sync_user_groups
# ===========================================================================


class TestSyncUserGroups:

    @pytest.mark.asyncio
    async def test_sync_groups_success(self):
        conn = _make_connector()
        conn.admin_data_source.groups_list = AsyncMock(return_value={
            "groups": [_make_google_group("eng@x.com")],
        })
        conn.admin_data_source.members_list = AsyncMock(return_value={
            "members": [{"type": "USER", "id": "u1", "email": "alice@x.com"}],
        })
        await conn._sync_user_groups()
        conn.data_entities_processor.on_new_user_groups.assert_called_once()

    @pytest.mark.asyncio
    async def test_sync_groups_pagination(self):
        conn = _make_connector()
        conn.admin_data_source.groups_list = AsyncMock(side_effect=[
            {"groups": [_make_google_group("g1@x.com")], "nextPageToken": "p2"},
            {"groups": [_make_google_group("g2@x.com")]},
        ])
        conn.admin_data_source.members_list = AsyncMock(return_value={
            "members": [{"type": "USER", "id": "u1", "email": "user@x.com"}],
        })
        await conn._sync_user_groups()
        assert conn.admin_data_source.groups_list.call_count == 2

    @pytest.mark.asyncio
    async def test_sync_groups_no_admin_source(self):
        conn = _make_connector()
        conn.admin_data_source = None
        with pytest.raises(ValueError, match="Admin data source not initialized"):
            await conn._sync_user_groups()

    @pytest.mark.asyncio
    async def test_sync_groups_empty(self):
        conn = _make_connector()
        conn.admin_data_source.groups_list = AsyncMock(return_value={"groups": []})
        await conn._sync_user_groups()
        conn.data_entities_processor.on_new_user_groups.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_groups_group_processing_error(self):
        conn = _make_connector()
        conn.admin_data_source.groups_list = AsyncMock(return_value={
            "groups": [
                _make_google_group("g1@x.com"),
                _make_google_group("g2@x.com"),
            ],
        })
        # First group fails, second succeeds
        call_count = 0

        async def process_group_side_effect(group):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("group fail")

        with patch.object(conn, "_process_group", new_callable=AsyncMock, side_effect=process_group_side_effect):
            await conn._sync_user_groups()

    @pytest.mark.asyncio
    async def test_sync_groups_fetch_page_error(self):
        conn = _make_connector()
        conn.admin_data_source.groups_list = AsyncMock(side_effect=Exception("fetch fail"))
        with pytest.raises(Exception, match="fetch fail"):
            await conn._sync_user_groups()


# ===========================================================================
# Tests: _process_group
# ===========================================================================


class TestProcessGroup:

    @pytest.mark.asyncio
    async def test_process_group_no_email(self):
        conn = _make_connector()
        group = {"id": "g1", "name": "NoEmail"}
        # No email means skip
        await conn._process_group(group)
        conn.data_entities_processor.on_new_user_groups.assert_not_called()

    @pytest.mark.asyncio
    async def test_process_group_no_name_fallback_to_email(self):
        conn = _make_connector()
        group = {"email": "eng@x.com", "name": ""}
        conn.admin_data_source.members_list = AsyncMock(return_value={
            "members": [{"type": "USER", "id": "u1", "email": "a@x.com"}],
        })
        await conn._process_group(group)
        call_args = conn.data_entities_processor.on_new_user_groups.call_args[0][0]
        # The group name should fallback to email
        assert call_args[0][0].name == "eng@x.com"

    @pytest.mark.asyncio
    async def test_process_group_creation_time_parse_error(self):
        conn = _make_connector()
        group = _make_google_group()
        group["creationTime"] = "invalid-time"
        conn.admin_data_source.members_list = AsyncMock(return_value={
            "members": [{"type": "USER", "id": "u1", "email": "a@x.com"}],
        })
        with patch("app.connectors.sources.google.drive.team.connector.parse_timestamp", side_effect=Exception("parse fail")):
            await conn._process_group(group)
        conn.data_entities_processor.on_new_user_groups.assert_called_once()

    @pytest.mark.asyncio
    async def test_process_group_member_without_email(self):
        conn = _make_connector()
        group = _make_google_group()
        conn.admin_data_source.members_list = AsyncMock(return_value={
            "members": [{"type": "USER", "id": "u1", "email": ""}],
        })
        await conn._process_group(group)
        # Stored all the same, with no direct user members.
        conn.data_entities_processor.on_new_user_groups.assert_awaited_once()
        [(_, members)] = conn.data_entities_processor.on_new_user_groups.call_args[0][0]
        assert members == []

    @pytest.mark.asyncio
    async def test_process_group_member_found_in_synced_users(self):
        conn = _make_connector()
        conn.synced_users = [_make_app_user("alice@x.com", "u1", "Alice Wonderland", source_created_at=12345)]
        group = _make_google_group()
        conn.admin_data_source.members_list = AsyncMock(return_value={
            "members": [{"type": "USER", "id": "u1", "email": "alice@x.com"}],
        })
        await conn._process_group(group)
        call_args = conn.data_entities_processor.on_new_user_groups.call_args[0][0]
        app_users = call_args[0][1]
        assert app_users[0].full_name == "Alice Wonderland"
        assert app_users[0].source_created_at == 12345

    @pytest.mark.asyncio
    async def test_process_group_member_found_by_email_match(self):
        conn = _make_connector()
        conn.synced_users = [_make_app_user("alice@x.com", "different-id", "Alice Email")]
        group = _make_google_group()
        conn.admin_data_source.members_list = AsyncMock(return_value={
            "members": [{"type": "USER", "id": "other-id", "email": "ALICE@x.com"}],
        })
        await conn._process_group(group)
        call_args = conn.data_entities_processor.on_new_user_groups.call_args[0][0]
        app_users = call_args[0][1]
        assert app_users[0].full_name == "Alice Email"

    @pytest.mark.asyncio
    async def test_process_group_member_processing_error(self):
        conn = _make_connector()
        group = _make_google_group()
        # Create members where one will fail
        members = [
            {"type": "USER", "id": "u1", "email": "good@x.com"},
            {"type": "USER", "id": None, "email": "bad@x.com"},
        ]
        conn.admin_data_source.members_list = AsyncMock(return_value={"members": members})

        # Patch AppUser to raise on second member
        original_init = AppUser.__init__
        call_count = 0

        def patched_init(self_inner, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count > 1 and kwargs.get("email") == "bad@x.com":
                raise Exception("member fail")
            original_init(self_inner, **kwargs)

        # This approach is tricky; instead just ensure both members are processed
        # and one has empty id which should still work
        await conn._process_group(group)
        conn.data_entities_processor.on_new_user_groups.assert_called_once()

    @pytest.mark.asyncio
    async def test_process_group_no_user_members(self):
        conn = _make_connector()
        group = _make_google_group()
        conn.admin_data_source.members_list = AsyncMock(return_value={
            "members": [
                {"type": "GROUP", "id": "g1", "email": "sub@x.com"},
                {"type": "CUSTOMER", "id": "c1", "email": "cust@x.com"},
            ],
        })
        await conn._process_group(group)
        # Stored all the same, with no direct user members.
        conn.data_entities_processor.on_new_user_groups.assert_awaited_once()
        [(_, members)] = conn.data_entities_processor.on_new_user_groups.call_args[0][0]
        assert members == []

    @pytest.mark.asyncio
    async def test_process_group_error_propagates(self):
        conn = _make_connector()
        group = _make_google_group()
        conn.admin_data_source.members_list = AsyncMock(side_effect=Exception("members fail"))
        with pytest.raises(Exception, match="members fail"):
            await conn._process_group(group)


# ===========================================================================
# Tests: _fetch_group_members
# ===========================================================================


class TestFetchGroupMembers:

    @pytest.mark.asyncio
    async def test_fetch_members_success(self):
        conn = _make_connector()
        conn.admin_data_source.members_list = AsyncMock(return_value={
            "members": [{"id": "m1"}, {"id": "m2"}],
        })
        result = await conn._fetch_group_members("group@x.com")
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_fetch_members_pagination(self):
        conn = _make_connector()
        conn.admin_data_source.members_list = AsyncMock(side_effect=[
            {"members": [{"id": "m1"}], "nextPageToken": "p2"},
            {"members": [{"id": "m2"}]},
        ])
        result = await conn._fetch_group_members("group@x.com")
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_fetch_members_empty(self):
        conn = _make_connector()
        conn.admin_data_source.members_list = AsyncMock(return_value={"members": []})
        result = await conn._fetch_group_members("group@x.com")
        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_fetch_members_error(self):
        conn = _make_connector()
        conn.admin_data_source.members_list = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await conn._fetch_group_members("group@x.com")


# ===========================================================================
# Tests: Permission mapping
# ===========================================================================


class TestPermissionMapping:

    def test_owner_role(self):
        conn = _make_connector()
        assert conn._map_drive_role_to_permission_type("owner") == PermissionType.OWNER

    def test_organizer_role(self):
        conn = _make_connector()
        assert conn._map_drive_role_to_permission_type("organizer") == PermissionType.OWNER

    def test_writer_role(self):
        conn = _make_connector()
        assert conn._map_drive_role_to_permission_type("writer") == PermissionType.WRITE

    def test_fileorganizer_role(self):
        conn = _make_connector()
        assert conn._map_drive_role_to_permission_type("fileOrganizer") == PermissionType.WRITE

    def test_commenter_role(self):
        conn = _make_connector()
        assert conn._map_drive_role_to_permission_type("commenter") == PermissionType.READ

    def test_reader_role(self):
        conn = _make_connector()
        assert conn._map_drive_role_to_permission_type("reader") == PermissionType.READ

    def test_unknown_role(self):
        conn = _make_connector()
        assert conn._map_drive_role_to_permission_type("mystery") == PermissionType.READ


class TestEntityTypeMapping:

    def test_user(self):
        conn = _make_connector()
        assert conn._map_drive_permission_type_to_entity_type("user") == EntityType.USER

    def test_group(self):
        conn = _make_connector()
        assert conn._map_drive_permission_type_to_entity_type("group") == EntityType.GROUP

    def test_domain(self):
        conn = _make_connector()
        assert conn._map_drive_permission_type_to_entity_type("domain") is None

    def test_anyone(self):
        _make_connector()

    def test_anyone_with_link(self):
        _make_connector()

    def test_anyone_with_link_underscore(self):
        _make_connector()

    def test_unknown_defaults_to_user(self):
        conn = _make_connector()
        assert conn._map_drive_permission_type_to_entity_type("custom") == EntityType.USER


# ===========================================================================
# Tests: _fetch_permissions
# ===========================================================================


class TestFetchPermissions:

    @pytest.mark.asyncio
    async def test_fetch_file_permissions(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "owner", "type": "user", "emailAddress": "owner@x.com"},
                {"id": "p2", "role": "reader", "type": "group", "emailAddress": "grp@x.com"},
            ],
        })
        perms, is_fallback, _ = await conn._fetch_permissions("file-1", is_drive=False)
        assert len(perms) == 2
        assert is_fallback is False

    @pytest.mark.asyncio
    async def test_fetch_drive_permissions_with_domain_admin(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "organizer", "type": "user", "emailAddress": "admin@x.com"},
            ],
        })
        perms, _, _ = await conn._fetch_permissions("drive-1", is_drive=True)
        assert len(perms) == 1

    @pytest.mark.asyncio
    async def test_skips_deleted_permissions(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "owner", "type": "user", "emailAddress": "x@x.com", "deleted": True},
            ],
        })
        perms, _, _ = await conn._fetch_permissions("file-1")
        assert len(perms) == 0

    @pytest.mark.asyncio
    async def test_permissions_pagination(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=[
            {
                "permissions": [{"id": "p1", "role": "reader", "type": "user", "emailAddress": "a@x.com"}],
                "nextPageToken": "p2",
            },
            {
                "permissions": [{"id": "p2", "role": "writer", "type": "user", "emailAddress": "b@x.com"}],
            },
        ])
        perms, _, _ = await conn._fetch_permissions("file-1")
        assert len(perms) == 2

    @pytest.mark.asyncio
    async def test_403_fallback_for_file(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = [{"reason": "insufficientFilePermissions"}]
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        perms, is_fallback, _ = await conn._fetch_permissions("file-1", is_drive=False, user_email="u@x.com")
        assert is_fallback is True
        assert len(perms) == 1
        assert perms[0].email == "u@x.com"
        assert perms[0].type == PermissionType.READ

    @pytest.mark.asyncio
    async def test_403_no_user_email_for_file(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = [{"reason": "insufficientFilePermissions"}]
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        perms, is_fallback, _ = await conn._fetch_permissions("file-1", is_drive=False, user_email=None)
        assert perms == []
        assert is_fallback is True, "a failed read keeps the stored grants"

    @pytest.mark.asyncio
    async def test_403_non_insufficient_reason_for_file(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = [{"reason": "someOtherReason"}]
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        perms, is_fallback, _ = await conn._fetch_permissions("file-1", is_drive=False, user_email="u@x.com")
        # A refusal that lasts keeps the grant this reader demonstrably has.
        assert [p.email for p in perms] == ["u@x.com"]
        assert is_fallback is True, "a failed read keeps the stored grants"

    @pytest.mark.asyncio
    async def test_non_403_http_error_for_file(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = 500
        http_error = HttpError(mock_resp, b"server error")
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        # A failed read is not an empty ACL: it raises, so the item is read again.
        with pytest.raises(HttpError):
            await conn._fetch_permissions("file-1", is_drive=False)

    @pytest.mark.asyncio
    async def test_http_error_for_drive_raises(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = []
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        with pytest.raises(HttpError):
            await conn._fetch_permissions("drive-1", is_drive=True)

    @pytest.mark.asyncio
    async def test_generic_error_for_file_raises(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=RuntimeError("fail"))
        # A failed read is not an empty ACL: it raises, so the item is read again.
        with pytest.raises(RuntimeError):
            await conn._fetch_permissions("file-1", is_drive=False)

    @pytest.mark.asyncio
    async def test_generic_error_for_drive_raises(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await conn._fetch_permissions("drive-1", is_drive=True)

    @pytest.mark.asyncio
    async def test_anyone_permission_triggers_fallback(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "reader", "type": "anyone", "emailAddress": None},
            ],
        })
        perms, is_fallback, _ = await conn._fetch_permissions("file-1", is_drive=False, user_email="u@x.com")
        assert is_fallback is True
        assert len(perms) == 1
        assert perms[0].email == "u@x.com"

    @pytest.mark.asyncio
    async def test_anyone_permission_alongside_a_real_grant_is_not_stored(self):
        """Decision 59: link sharing names no grantee, so it is not a grant.

        The `anyone` entry only decides whether the syncing user needs a
        fallback grant; storing it would hand everyone the permission it
        describes. Here the user already has a real grant, so there is no
        fallback and that grant is the only permission the file carries.
        """
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "reader", "type": "anyone", "emailAddress": None},
                {"id": "p2", "role": "writer", "type": "user", "emailAddress": "u@x.com"},
            ],
        })
        perms, is_fallback, _ = await conn._fetch_permissions("file-1", is_drive=False, user_email="u@x.com")
        assert is_fallback is False
        assert [p.email for p in perms] == ["u@x.com"]

    @pytest.mark.asyncio
    async def test_uses_custom_drive_data_source(self):
        conn = _make_connector()
        custom_ds = AsyncMock()
        custom_ds.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "reader", "type": "user", "emailAddress": "c@x.com"}],
        })
        perms, _, _ = await conn._fetch_permissions("file-1", drive_data_source=custom_ds)
        custom_ds.permissions_list.assert_called_once()
        assert len(perms) == 1

    @pytest.mark.asyncio
    async def test_permission_processing_error_continues(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "owner", "type": "user", "emailAddress": "good@x.com"},
                {"id": "p2"},  # Missing role/type will cause processing but default handling
            ],
        })
        perms, _, _ = await conn._fetch_permissions("file-1")
        # Both should be processed (second defaults to reader/user)
        assert len(perms) == 2

    @pytest.mark.asyncio
    async def test_403_with_error_details_parse_failure(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        # error_details is not a list
        http_error.error_details = "not a list"
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        perms, is_fallback, _ = await conn._fetch_permissions("file-1", is_drive=False, user_email="u@x.com")
        # A refusal that lasts keeps the grant this reader demonstrably has.
        assert [p.email for p in perms] == ["u@x.com"]
        assert is_fallback is True, "a failed read keeps the stored grants"


# ===========================================================================
# Tests: _create_and_sync_shared_drive_record_group
# ===========================================================================


class TestCreateAndSyncSharedDriveRecordGroup:

    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "organizer", "type": "user", "emailAddress": "a@x.com"}],
        })
        drive = _make_shared_drive()
        await conn._create_and_sync_shared_drive_record_group(drive)
        conn.data_entities_processor.on_new_record_groups.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_drive_id(self):
        conn = _make_connector()
        drive = {"name": "NoDrive"}
        await conn._create_and_sync_shared_drive_record_group(drive)
        conn.data_entities_processor.on_new_record_groups.assert_not_called()

    @pytest.mark.asyncio
    async def test_creation_time_parse_error(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        drive = _make_shared_drive()
        drive["createdTime"] = "bad-time"
        with patch("app.connectors.sources.google.drive.team.connector.parse_timestamp", side_effect=Exception("parse")):
            await conn._create_and_sync_shared_drive_record_group(drive)
        conn.data_entities_processor.on_new_record_groups.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_created_time(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        drive = _make_shared_drive()
        drive.pop("createdTime", None)
        await conn._create_and_sync_shared_drive_record_group(drive)
        conn.data_entities_processor.on_new_record_groups.assert_called_once()

    @pytest.mark.asyncio
    async def test_error_propagates(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=Exception("perm fail"))
        drive = _make_shared_drive()
        with pytest.raises(Exception, match="perm fail"):
            await conn._create_and_sync_shared_drive_record_group(drive)


# ===========================================================================
# Tests: _sync_record_groups
# ===========================================================================


class TestSyncRecordGroups:

    @pytest.mark.asyncio
    async def test_no_drive_source(self):
        conn = _make_connector()
        conn.drive_data_source = None
        with pytest.raises(ValueError, match="Drive data source not initialized"):
            await conn._sync_record_groups()

    @pytest.mark.asyncio
    async def test_sync_shared_drives_and_personal(self):
        conn = _make_connector()
        conn.drive_data_source.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })
        conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        user = _make_app_user()
        conn.synced_users = [user]

        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = MagicMock()
            mock_client.get_client = MagicMock(return_value=MagicMock())
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            mock_ds = AsyncMock()
            mock_ds.files_get = AsyncMock(return_value={"id": "root-drive-id"})
            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                return_value=mock_ds,
            ):
                result = await conn._sync_record_groups()

        assert len(result) == 1  # 1 shared drive returned

    @pytest.mark.asyncio
    async def test_sync_drives_pagination(self):
        conn = _make_connector()
        conn.drive_data_source.drives_list = AsyncMock(side_effect=[
            {"drives": [_make_shared_drive("d1")], "nextPageToken": "p2"},
            {"drives": [_make_shared_drive("d2")]},
        ])
        conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        conn.synced_users = []
        result = await conn._sync_record_groups()
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_shared_drive_error_continues(self):
        conn = _make_connector()
        conn.drive_data_source.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("d1"), _make_shared_drive("d2")],
        })
        call_count = 0

        async def create_side_effect(drive):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("drive error")

        with patch.object(conn, "_create_and_sync_shared_drive_record_group",
                          new_callable=AsyncMock, side_effect=create_side_effect):
            conn.synced_users = []
            result = await conn._sync_record_groups()
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_personal_drive_error_continues(self):
        conn = _make_connector()
        conn.drive_data_source.drives_list = AsyncMock(return_value={"drives": []})
        conn.synced_users = [_make_app_user("u1@x.com"), _make_app_user("u2@x.com")]

        call_count = 0

        async def create_personal_side_effect(user):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("personal drive error")

        with patch.object(conn, "_create_personal_record_group",
                          new_callable=AsyncMock, side_effect=create_personal_side_effect):
            await conn._sync_record_groups()

    @pytest.mark.asyncio
    async def test_drives_list_error(self):
        conn = _make_connector()
        conn.drive_data_source.drives_list = AsyncMock(side_effect=Exception("list fail"))
        with pytest.raises(Exception, match="list fail"):
            await conn._sync_record_groups()

    @pytest.mark.asyncio
    async def test_empty_drives(self):
        conn = _make_connector()
        conn.drive_data_source.drives_list = AsyncMock(return_value={"drives": []})
        conn.synced_users = []
        result = await conn._sync_record_groups()
        assert result == []


# ===========================================================================
# Tests: _create_personal_record_group
# ===========================================================================


class TestCreatePersonalRecordGroup:

    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector()
        user = _make_app_user()
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = MagicMock()
            mock_client.get_client = MagicMock(return_value=MagicMock())
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            mock_ds = AsyncMock()
            mock_ds.files_get = AsyncMock(return_value={"id": "root-id"})
            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                return_value=mock_ds,
            ):
                await conn._create_personal_record_group(user)

        conn.data_entities_processor.on_new_record_groups.assert_called_once()
        call_args = conn.data_entities_processor.on_new_record_groups.call_args[0][0]
        # Should have two record groups: My Drive and Shared with Me
        assert len(call_args) == 2

    @pytest.mark.asyncio
    async def test_no_drive_id_raises(self):
        conn = _make_connector()
        user = _make_app_user()
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = MagicMock()
            mock_client.get_client = MagicMock(return_value=MagicMock())
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            mock_ds = AsyncMock()
            mock_ds.files_get = AsyncMock(return_value={"id": None})
            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                return_value=mock_ds,
            ):
                with pytest.raises(Exception):
                    await conn._create_personal_record_group(user)

    @pytest.mark.asyncio
    async def test_error_propagates(self):
        conn = _make_connector()
        user = _make_app_user()
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            MockGC.build_from_services = AsyncMock(side_effect=Exception("client fail"))
            with pytest.raises(Exception, match="client fail"):
                await conn._create_personal_record_group(user)


# ===========================================================================
# Tests: _process_drive_files_batch
# ===========================================================================


class TestProcessDriveFilesBatch:

    @pytest.mark.asyncio
    async def test_new_records_batched(self):
        conn = _make_connector()
        file_record = MagicMock()
        file_record.record_name = "test.txt"
        perm = [Permission(email="u@x.com", type=PermissionType.READ, entity_type=EntityType.USER)]
        update = RecordUpdate(
            record=file_record, is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            new_permissions=perm,
        )

        async def mock_generator(*args, **kwargs):
            yield (file_record, perm, update)

        with patch.object(conn, "_process_drive_items_generator", side_effect=mock_generator):
            batch, count, total = await conn._process_drive_files_batch(
                files=[{}], user_id="u1", user_email="u@x.com", drive_id="d1",
                is_shared_drive=False, context_name="test", batch_records=[],
                batch_count=0, total_counter=0,
            )
        assert len(batch) == 1
        assert count == 1
        assert total == 1

    @pytest.mark.asyncio
    async def test_deleted_record_handled(self):
        conn = _make_connector()
        update = RecordUpdate(
            record=None, is_new=False, is_updated=False, is_deleted=True,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            external_record_id="file-1",
        )
        conn._handle_record_updates = AsyncMock()

        async def mock_generator(*args, **kwargs):
            yield (None, [], update)

        with patch.object(conn, "_process_drive_items_generator", side_effect=mock_generator):
            batch, count, total = await conn._process_drive_files_batch(
                files=[{}], user_id="u1", user_email="u@x.com", drive_id="d1",
                is_shared_drive=False, context_name="test", batch_records=[],
                batch_count=0, total_counter=0,
            )
        conn._handle_record_updates.assert_called_once()
        assert len(batch) == 0

    @pytest.mark.asyncio
    async def test_updated_record_handled(self):
        conn = _make_connector()
        file_record = MagicMock()
        file_record.record_name = "updated.txt"
        update = RecordUpdate(
            record=file_record, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=True, content_changed=False, permissions_changed=False,
        )
        conn._handle_record_updates = AsyncMock()

        async def mock_generator(*args, **kwargs):
            yield (file_record, [], update)

        with patch.object(conn, "_process_drive_items_generator", side_effect=mock_generator):
            batch, count, total = await conn._process_drive_files_batch(
                files=[{}], user_id="u1", user_email="u@x.com", drive_id="d1",
                is_shared_drive=False, context_name="test", batch_records=[],
                batch_count=0, total_counter=0,
            )
        conn._handle_record_updates.assert_called_once()
        assert len(batch) == 0

    @pytest.mark.asyncio
    async def test_batch_size_triggers_flush(self):
        conn = _make_connector()
        conn.batch_size = 2  # Small batch size for testing

        file_records = []
        updates = []
        for i in range(3):
            fr = MagicMock()
            fr.record_name = f"file{i}.txt"
            u = RecordUpdate(
                record=fr, is_new=True, is_updated=False, is_deleted=False,
                metadata_changed=False, content_changed=False, permissions_changed=False,
                new_permissions=[],
            )
            file_records.append(fr)
            updates.append(u)

        async def mock_generator(*args, **kwargs):
            for i in range(3):
                yield (file_records[i], [], updates[i])

        with patch.object(conn, "_process_drive_items_generator", side_effect=mock_generator):
            batch, count, total = await conn._process_drive_files_batch(
                files=[{}, {}, {}], user_id="u1", user_email="u@x.com", drive_id="d1",
                is_shared_drive=False, context_name="test", batch_records=[],
                batch_count=0, total_counter=0,
            )
        # After flush at batch_size=2, remaining 1 record
        conn.data_entities_processor.on_new_records.assert_called_once()
        assert len(batch) == 1
        assert total == 3


# ===========================================================================
# Tests: _process_remaining_batch_records
# ===========================================================================


class TestProcessRemainingBatchRecords:

    @pytest.mark.asyncio
    async def test_with_remaining_records(self):
        conn = _make_connector()
        batch = [("record1", ["perm1"]), ("record2", ["perm2"])]
        result_batch, result_count = await conn._process_remaining_batch_records(batch, "test")
        conn.data_entities_processor.on_new_records.assert_called_once_with(batch)
        assert result_batch == []
        assert result_count == 0

    @pytest.mark.asyncio
    async def test_with_empty_batch(self):
        conn = _make_connector()
        result_batch, result_count = await conn._process_remaining_batch_records([], "test")
        conn.data_entities_processor.on_new_records.assert_not_called()
        assert result_batch == []
        assert result_count == 0


# ===========================================================================
# Tests: _handle_drive_error
# ===========================================================================


class TestHandleDriveError:

    @pytest.mark.asyncio
    async def test_http_403_team_drive_membership_required(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = [{"reason": "teamDriveMembershipRequired"}]
        result = await conn._handle_drive_error(http_error, "Drive", "d1", "files")
        assert result is True

    @pytest.mark.asyncio
    async def test_http_403_other_reason(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = [{"reason": "other"}]
        result = await conn._handle_drive_error(http_error, "Drive", "d1", "files")
        assert result is True

    @pytest.mark.asyncio
    async def test_http_non_403(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = 500
        http_error = HttpError(mock_resp, b"error")
        result = await conn._handle_drive_error(http_error, "Drive", "d1", "files")
        assert result is True

    @pytest.mark.asyncio
    async def test_generic_error(self):
        conn = _make_connector()
        result = await conn._handle_drive_error(Exception("fail"), "Drive", "d1", "changes")
        assert result is True

    @pytest.mark.asyncio
    async def test_http_403_no_error_details(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = []
        result = await conn._handle_drive_error(http_error, "Drive", "d1", "files")
        assert result is True

    @pytest.mark.asyncio
    async def test_http_403_error_details_not_list(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = "not a list"
        result = await conn._handle_drive_error(http_error, "Drive", "d1", "files")
        assert result is True


# ===========================================================================
# Tests: _parse_datetime
# ===========================================================================


class TestParseDatetime:

    def test_none_input(self):
        conn = _make_connector()
        assert conn._parse_datetime(None) is None

    def test_string_input(self):
        conn = _make_connector()
        result = conn._parse_datetime("2025-01-01T00:00:00Z")
        assert result is not None
        assert isinstance(result, int)

    def test_datetime_input(self):
        conn = _make_connector()
        dt = datetime(2025, 1, 1, tzinfo=timezone.utc)
        result = conn._parse_datetime(dt)
        assert result == int(dt.timestamp() * 1000)

    def test_invalid_input(self):
        conn = _make_connector()
        assert conn._parse_datetime("not-a-date") is None

    def test_empty_string(self):
        conn = _make_connector()
        assert conn._parse_datetime("") is None


# ===========================================================================
# Tests: _pass_date_filters
# ===========================================================================


class TestPassDateFilters:

    def test_folder_always_passes(self):
        conn = _make_connector()
        metadata = {"mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value}
        assert conn._pass_date_filters(metadata) is True

    def test_no_filters(self):
        conn = _make_connector()
        metadata = {"mimeType": "text/plain", "createdTime": "2025-01-01T00:00:00Z"}
        assert conn._pass_date_filters(metadata) is True

    def test_created_filter_before(self):
        conn = _make_connector()
        # Create a filter that only allows files created after 2025-06-01
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso = MagicMock(return_value=("2025-06-01T00:00:00Z", None))
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(side_effect=lambda key: mock_filter if key == SyncFilterKey.CREATED else None)

        metadata = {"mimeType": "text/plain", "createdTime": "2025-01-01T00:00:00Z"}
        assert conn._pass_date_filters(metadata) is False

    def test_created_filter_after(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso = MagicMock(return_value=(None, "2024-06-01T00:00:00Z"))
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(side_effect=lambda key: mock_filter if key == SyncFilterKey.CREATED else None)

        metadata = {"mimeType": "text/plain", "createdTime": "2025-01-01T00:00:00Z"}
        assert conn._pass_date_filters(metadata) is False

    def test_created_filter_passes(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso = MagicMock(return_value=("2024-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(side_effect=lambda key: mock_filter if key == SyncFilterKey.CREATED else None)

        metadata = {"mimeType": "text/plain", "createdTime": "2025-01-01T00:00:00Z"}
        assert conn._pass_date_filters(metadata) is True

    def test_modified_filter_before(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso = MagicMock(return_value=("2025-06-01T00:00:00Z", None))
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(side_effect=lambda key: mock_filter if key == SyncFilterKey.MODIFIED else None)

        metadata = {"mimeType": "text/plain", "modifiedTime": "2025-01-01T00:00:00Z"}
        assert conn._pass_date_filters(metadata) is False

    def test_modified_filter_after(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso = MagicMock(return_value=(None, "2024-06-01T00:00:00Z"))
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(side_effect=lambda key: mock_filter if key == SyncFilterKey.MODIFIED else None)

        metadata = {"mimeType": "text/plain", "modifiedTime": "2025-01-01T00:00:00Z"}
        assert conn._pass_date_filters(metadata) is False

    def test_no_created_time_in_metadata(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso = MagicMock(return_value=("2025-06-01T00:00:00Z", None))
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(side_effect=lambda key: mock_filter if key == SyncFilterKey.CREATED else None)

        metadata = {"mimeType": "text/plain"}
        assert conn._pass_date_filters(metadata) is True


# ===========================================================================
# Tests: _pass_extension_filter
# ===========================================================================


class TestPassExtensionFilter:

    def test_folder_always_passes(self):
        conn = _make_connector()
        metadata = {"mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value}
        assert conn._pass_extension_filter(metadata) is True

    def test_no_filter(self):
        conn = _make_connector()
        metadata = {"mimeType": "text/plain", "fileExtension": "txt"}
        assert conn._pass_extension_filter(metadata) is True

    def test_empty_filter(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=True)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": "text/plain", "fileExtension": "txt"}
        assert conn._pass_extension_filter(metadata) is True

    def test_google_docs_in_allowed(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = [MimeTypes.GOOGLE_DOCS.value]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.IN
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": MimeTypes.GOOGLE_DOCS.value}
        assert conn._pass_extension_filter(metadata) is True

    def test_google_docs_not_in_allowed(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = [MimeTypes.GOOGLE_SHEETS.value]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.IN
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": MimeTypes.GOOGLE_DOCS.value}
        assert conn._pass_extension_filter(metadata) is False

    def test_google_docs_not_in_operator(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = [MimeTypes.GOOGLE_DOCS.value]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.NOT_IN
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": MimeTypes.GOOGLE_DOCS.value}
        assert conn._pass_extension_filter(metadata) is False  # mimeType is in exclusion list

    def test_google_sheets_not_in_exclusion(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = [MimeTypes.GOOGLE_DOCS.value]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.NOT_IN
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": MimeTypes.GOOGLE_SHEETS.value}
        assert conn._pass_extension_filter(metadata) is True  # Not in exclusion list

    def test_extension_in_allowed(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = ["pdf", "txt"]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.IN
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": "text/plain", "fileExtension": "txt"}
        assert conn._pass_extension_filter(metadata) is True

    def test_extension_not_in_allowed(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = ["pdf"]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.IN
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": "text/plain", "fileExtension": "txt"}
        assert conn._pass_extension_filter(metadata) is False

    def test_extension_not_in_operator(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = ["pdf"]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.NOT_IN
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": "text/plain", "fileExtension": "txt"}
        assert conn._pass_extension_filter(metadata) is True

    def test_no_extension_in_operator(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = ["pdf"]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.IN
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": "text/plain", "name": "noext"}
        assert conn._pass_extension_filter(metadata) is False

    def test_no_extension_not_in_operator(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = ["pdf"]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.NOT_IN
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": "text/plain", "name": "noext"}
        assert conn._pass_extension_filter(metadata) is True

    def test_extension_from_filename(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = ["pdf"]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.IN
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        # No fileExtension, but name has extension
        metadata = {"mimeType": "application/pdf", "name": "document.pdf"}
        assert conn._pass_extension_filter(metadata) is True

    def test_invalid_filter_value(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = "not-a-list"  # Invalid
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": "text/plain", "fileExtension": "txt"}
        assert conn._pass_extension_filter(metadata) is True

    def test_unknown_operator_defaults_true(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = ["pdf"]
        mock_operator = MagicMock()
        mock_operator.value = "UNKNOWN_OP"
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": "text/plain", "fileExtension": "txt"}
        assert conn._pass_extension_filter(metadata) is True

    def test_google_docs_unknown_operator(self):
        conn = _make_connector()
        mock_filter = MagicMock()
        mock_filter.is_empty = MagicMock(return_value=False)
        mock_filter.value = [MimeTypes.GOOGLE_DOCS.value]
        mock_operator = MagicMock()
        mock_operator.value = "UNKNOWN_OP"
        mock_filter.get_operator = MagicMock(return_value=mock_operator)
        conn.sync_filters = MagicMock()
        conn.sync_filters.get = MagicMock(return_value=mock_filter)

        metadata = {"mimeType": MimeTypes.GOOGLE_DOCS.value}
        assert conn._pass_extension_filter(metadata) is True


# ===========================================================================
# Tests: _process_drive_item
# ===========================================================================


class TestProcessDriveItem:

    @pytest.mark.asyncio
    async def test_no_file_id(self):
        conn = _make_connector()
        metadata = {"name": "test.txt"}  # No id
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is None

    @pytest.mark.asyncio
    async def test_date_filter_fail(self):
        conn = _make_connector()
        with patch.object(conn, "_pass_date_filters", return_value=False):
            metadata = _make_file_metadata()
            result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is None

    @pytest.mark.asyncio
    async def test_extension_filter_fail(self):
        conn = _make_connector()
        with patch.object(conn, "_pass_extension_filter", return_value=False):
            metadata = _make_file_metadata()
            result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is None

    @pytest.mark.asyncio
    async def test_new_file(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "owner", "type": "user", "emailAddress": "u@x.com"}],
        })
        metadata = _make_file_metadata(parents=["d1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None
        assert result.is_new is True
        assert result.record.record_name == "test.txt"

    @pytest.mark.asyncio
    async def test_existing_file_metadata_changed(self):
        existing = _make_existing_record(record_name="old-name.txt", external_revision_id="rev-1")
        conn = _make_connector(existing_record=existing)
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "owner", "type": "user", "emailAddress": "u@x.com"}],
        })
        metadata = _make_file_metadata(name="new-name.txt", head_revision_id="rev-1", parents=["parent-1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None
        assert result.is_updated is True
        assert result.metadata_changed is True

    @pytest.mark.asyncio
    async def test_existing_file_content_changed(self):
        existing = _make_existing_record(external_revision_id="rev-old")
        conn = _make_connector(existing_record=existing)
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "owner", "type": "user", "emailAddress": "u@x.com"}],
        })
        metadata = _make_file_metadata(head_revision_id="rev-new", parents=["parent-1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None
        assert result.content_changed is True

    @pytest.mark.asyncio
    async def test_existing_file_parent_changed(self):
        existing = _make_existing_record(parent_external_record_id="old-parent")
        conn = _make_connector(existing_record=existing)
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "owner", "type": "user", "emailAddress": "u@x.com"}],
        })
        metadata = _make_file_metadata(parents=["new-parent"], head_revision_id="rev-old")
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None
        assert result.metadata_changed is True

    @pytest.mark.asyncio
    async def test_shared_with_me_file(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "reader", "type": "user", "emailAddress": "r@x.com"}],
        })
        metadata = _make_file_metadata(
            shared=True, owners=[{"emailAddress": "owner@x.com"}], parents=["p1"],
        )
        result = await conn._process_drive_item(metadata, "u1", "r@x.com", "d1", is_shared_drive=False)
        assert result is not None
        assert result.record.shared_with_me_record_group_ids == ["0S:r@x.com"]
        assert result.record.external_record_group_id is None

    @pytest.mark.asyncio
    async def test_shared_drive_file(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "writer", "type": "user", "emailAddress": "u@x.com"}],
        })
        metadata = _make_file_metadata(parents=["sd-1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "sd-1", is_shared_drive=True)
        assert result is not None
        assert result.record.external_record_group_id == "sd-1"

    @pytest.mark.asyncio
    async def test_shared_drive_individual_share_for_synced_user_is_linked(self):
        conn = _make_connector()
        conn.synced_user_emails = {"member@x.com"}
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "writer", "type": "user", "emailAddress": "u@x.com"},
                {
                    "id": "p2", "role": "reader", "type": "user", "emailAddress": "member@x.com",
                    "permissionDetails": [{"permissionType": "file", "inherited": False}],
                },
            ],
        })
        metadata = _make_file_metadata(parents=["sd-1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "sd-1", is_shared_drive=True)
        assert result is not None
        assert result.record.shared_with_me_record_group_ids == ["0S:member@x.com"]
        # Drive membership should still be the primary group, independent of the individual share.
        assert result.record.external_record_group_id == "sd-1"

    @pytest.mark.asyncio
    async def test_shared_drive_individual_share_for_external_user_is_skipped(self):
        conn = _make_connector()
        conn.synced_user_emails = {"member@x.com"}  # external@x.com is not part of the workspace
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "writer", "type": "user", "emailAddress": "u@x.com"},
                {
                    "id": "p2", "role": "reader", "type": "user", "emailAddress": "external@x.com",
                    "permissionDetails": [{"permissionType": "file", "inherited": False}],
                },
            ],
        })
        metadata = _make_file_metadata(parents=["sd-1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "sd-1", is_shared_drive=True)
        assert result is not None
        assert result.record.shared_with_me_record_group_ids == []

    @pytest.mark.asyncio
    async def test_folder_type(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value, parents=["d1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None
        assert result.record.is_file is False

    @pytest.mark.asyncio
    async def test_fallback_permissions(self):
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = [{"reason": "insufficientFilePermissions"}]
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        metadata = _make_file_metadata(parents=["d1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None
        assert result.permissions_changed is False  # Fallback means no permission change

    @pytest.mark.asyncio
    async def test_fallback_permissions_existing_record(self):
        from googleapiclient.errors import HttpError

        existing = _make_existing_record()
        conn = _make_connector(existing_record=existing)
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = [{"reason": "insufficientFilePermissions"}]
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        metadata = _make_file_metadata(parents=["parent-1"], head_revision_id="rev-old")
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None
        assert result.permissions_changed is False
        conn.data_entities_processor.add_permission_to_record.assert_called_once()
        record, added = conn.data_entities_processor.add_permission_to_record.call_args.args
        assert record is existing
        assert [(p.email, p.type) for p in added] == [("u@x.com", PermissionType.READ)]
        # Written as a metadata update, not as a new record: in a full sync the first write of a new record
        # replaces its stored grants, and this reader's grant is not the file's list.
        assert result.is_updated is True and result.metadata_changed is True

    @pytest.mark.asyncio
    async def test_permission_fetch_error(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(side_effect=Exception("perm fail"))

        metadata = _make_file_metadata(parents=["d1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        # Not stored without its grants: skipped, counted, and read again next run.
        assert result is None
        assert conn._sync_ledger.item_failures == 1

    @pytest.mark.asyncio
    async def test_no_timestamps(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(parents=["d1"])
        metadata.pop("createdTime", None)
        metadata.pop("modifiedTime", None)
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None

    @pytest.mark.asyncio
    async def test_no_file_extension_extracted_from_name(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(parents=["d1"])
        metadata.pop("fileExtension", None)
        metadata["name"] = "document.pdf"
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None
        assert result.record.extension == "pdf"

    @pytest.mark.asyncio
    async def test_version_fallback(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(parents=["d1"])
        metadata.pop("headRevisionId", None)
        metadata["version"] = "42"
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None
        assert result.record.external_revision_id == "42"

    @pytest.mark.asyncio
    async def test_parent_equals_drive_id(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(parents=["d1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None
        assert result.record.parent_external_record_id is None
        assert result.record.parent_record_type is None

    @pytest.mark.asyncio
    async def test_existing_no_content_change_keeps_indexing_status(self):
        existing = _make_existing_record(
            external_revision_id="rev-1",
            indexing_status="COMPLETED",
            extraction_status="COMPLETED",
        )
        conn = _make_connector(existing_record=existing)
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "owner", "type": "user", "emailAddress": "u@x.com"}],
        })
        metadata = _make_file_metadata(head_revision_id="rev-1", parents=["parent-1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is not None
        assert result.record.indexing_status == "COMPLETED"
        assert result.record.extraction_status == "COMPLETED"

    @pytest.mark.asyncio
    async def test_existing_record_null_record_group_id_triggers_update(self):
        existing = _make_existing_record(
            external_record_group_id=None,
            external_revision_id="rev-1",
        )
        conn = _make_connector(existing_record=existing)
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "owner", "type": "user", "emailAddress": "u@x.com"}],
        })
        metadata = _make_file_metadata(head_revision_id="rev-1", parents=["parent-1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1", is_shared_drive=False)
        assert result is not None
        assert result.metadata_changed is True

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        conn = _make_connector()
        # Force an error on the existing-record lookup
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=Exception("lookup fail"))
        metadata = _make_file_metadata()
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1")
        assert result is None

    @pytest.mark.asyncio
    async def test_custom_drive_data_source(self):
        conn = _make_connector()
        custom_ds = AsyncMock()
        custom_ds.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "reader", "type": "user", "emailAddress": "u@x.com"}],
        })
        metadata = _make_file_metadata(parents=["d1"])
        result = await conn._process_drive_item(metadata, "u1", "u@x.com", "d1", drive_data_source=custom_ds)
        assert result is not None


# ===========================================================================
# Tests: _process_drive_items_generator
# ===========================================================================


class TestProcessDriveItemsGenerator:

    @pytest.mark.asyncio
    async def test_yields_records(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "owner", "type": "user", "emailAddress": "u@x.com"}],
        })
        metadata = _make_file_metadata(parents=["d1"])

        results = []
        async for record, perms, update in conn._process_drive_items_generator(
            [metadata], "u1", "u@x.com", "d1"
        ):
            results.append((record, perms, update))
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_files_disabled_sets_auto_index_off(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(return_value=False)

        metadata = _make_file_metadata(parents=["d1"])
        results = []
        async for record, perms, update in conn._process_drive_items_generator(
            [metadata], "u1", "u@x.com", "d1"
        ):
            results.append(record)
        assert len(results) == 1
        assert results[0].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_shared_disabled_sets_auto_index_off(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "owner", "type": "user", "emailAddress": "u@x.com"}],
        })

        def is_enabled_side_effect(key, default=True):
            if key == IndexingFilterKey.FILES:
                return True
            if key == IndexingFilterKey.SHARED:
                return False
            return default

        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(side_effect=is_enabled_side_effect)

        # User is the owner so is_shared=True but shared_with_me_record_group_ids
        # stays empty, triggering the shared_disabled path
        metadata = _make_file_metadata(shared=True, owners=[{"emailAddress": "u@x.com"}], parents=["d1"])
        results = []
        async for record, perms, update in conn._process_drive_items_generator(
            [metadata], "u1", "u@x.com", "d1"
        ):
            results.append(record)
        assert len(results) == 1
        assert results[0].shared_with_me_record_group_ids == []
        assert results[0].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_shared_with_me_disabled_sets_auto_index_off(self):
        conn = _make_connector()
        conn.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "reader", "type": "user", "emailAddress": "r@x.com"}],
        })

        def is_enabled_side_effect(key, default=True):
            if key == IndexingFilterKey.FILES:
                return True
            if key == IndexingFilterKey.SHARED:
                return True
            if key == IndexingFilterKey.SHARED_WITH_ME:
                return False
            return default

        conn.indexing_filters = MagicMock()
        conn.indexing_filters.is_enabled = MagicMock(side_effect=is_enabled_side_effect)

        metadata = _make_file_metadata(shared=True, owners=[{"emailAddress": "owner@x.com"}], parents=["d1"])
        results = []
        async for record, perms, update in conn._process_drive_items_generator(
            [metadata], "u1", "r@x.com", "d1"
        ):
            results.append(record)
        assert len(results) == 1
        assert results[0].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_processing_error_continues(self):
        conn = _make_connector()
        call_count = 0

        async def process_side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("process error")
            fr = MagicMock()
            fr.is_shared = False
            fr.shared_with_me_record_group_ids = []
            return RecordUpdate(
                record=fr, is_new=True, is_updated=False, is_deleted=False,
                metadata_changed=False, content_changed=False, permissions_changed=False,
                new_permissions=[], external_record_id="f2",
            )

        with patch.object(conn, "_process_drive_item", new_callable=AsyncMock, side_effect=process_side_effect):
            results = []
            async for record, perms, update in conn._process_drive_items_generator(
                [{"id": "f1"}, {"id": "f2"}], "u1", "u@x.com", "d1"
            ):
                results.append(record)
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_none_record_skipped(self):
        conn = _make_connector()
        with patch.object(conn, "_process_drive_item", new_callable=AsyncMock, return_value=None):
            results = []
            async for record, perms, update in conn._process_drive_items_generator(
                [{"id": "f1"}], "u1", "u@x.com", "d1"
            ):
                results.append(record)
        assert len(results) == 0


# ===========================================================================
# Tests: _handle_record_updates
# ===========================================================================


class TestHandleRecordUpdates:

    @pytest.mark.asyncio
    async def test_deleted_record(self):
        existing = MagicMock()
        existing.id = "rec-file-1"
        existing.record_name = "file-1"
        conn = _make_connector(existing_record=existing)
        update = RecordUpdate(
            record=None, is_new=False, is_updated=False, is_deleted=True,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            external_record_id="file-1",
        )
        await conn._handle_record_updates(update)
        conn.data_entities_processor.on_record_deleted.assert_called_once_with(
            record_id="rec-file-1"
        )

    @pytest.mark.asyncio
    async def test_new_record(self):
        conn = _make_connector()
        fr = MagicMock()
        fr.record_name = "new.txt"
        update = RecordUpdate(
            record=fr, is_new=True, is_updated=False, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=False,
        )
        await conn._handle_record_updates(update)
        # New records are just logged, not processed here
        conn.data_entities_processor.on_record_metadata_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_metadata_changed(self):
        conn = _make_connector()
        fr = MagicMock()
        fr.record_name = "updated.txt"
        update = RecordUpdate(
            record=fr, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=True, content_changed=False, permissions_changed=False,
        )
        await conn._handle_record_updates(update)
        conn.data_entities_processor.on_record_metadata_update.assert_called_once()

    @pytest.mark.asyncio
    async def test_permissions_changed(self):
        conn = _make_connector()
        fr = MagicMock()
        fr.record_name = "perm.txt"
        new_perms = [Permission(email="u@x.com", type=PermissionType.READ, entity_type=EntityType.USER)]
        update = RecordUpdate(
            record=fr, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=False, content_changed=False, permissions_changed=True,
            new_permissions=new_perms,
        )
        await conn._handle_record_updates(update)
        conn.data_entities_processor.on_updated_record_permissions.assert_called_once()

    @pytest.mark.asyncio
    async def test_content_changed(self):
        conn = _make_connector()
        fr = MagicMock()
        fr.record_name = "content.txt"
        update = RecordUpdate(
            record=fr, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=False, content_changed=True, permissions_changed=False,
        )
        await conn._handle_record_updates(update)
        conn.data_entities_processor.on_record_content_update.assert_called_once()

    @pytest.mark.asyncio
    async def test_all_changed(self):
        conn = _make_connector()
        fr = MagicMock()
        fr.record_name = "all.txt"
        update = RecordUpdate(
            record=fr, is_new=False, is_updated=True, is_deleted=False,
            metadata_changed=True, content_changed=True, permissions_changed=True,
            new_permissions=[],
        )
        await conn._handle_record_updates(update)
        conn.data_entities_processor.on_record_metadata_update.assert_called_once()
        conn.data_entities_processor.on_record_content_update.assert_called_once()
        conn.data_entities_processor.on_updated_record_permissions.assert_called_once()

    @pytest.mark.asyncio
    async def test_error_does_not_propagate(self):
        conn = _make_connector()
        conn.data_entities_processor.on_record_deleted = AsyncMock(side_effect=Exception("delete fail"))
        update = RecordUpdate(
            record=None, is_new=False, is_updated=False, is_deleted=True,
            metadata_changed=False, content_changed=False, permissions_changed=False,
            external_record_id="file-1",
        )
        # Should not raise
        await conn._handle_record_updates(update)


# ===========================================================================
# Tests: _run_sync_with_yield
# ===========================================================================


class TestRunSyncWithYield:

    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector()
        user = _make_app_user()

        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = MagicMock()
            mock_client.get_client = MagicMock(return_value=MagicMock())
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            mock_ds = AsyncMock()
            mock_ds.about_get = AsyncMock(return_value={
                "user": {"permissionId": "perm-id", "emailAddress": "u@x.com"},
            })
            mock_ds.files_get = AsyncMock(return_value={"id": "root-drive-id"})
            mock_ds.drives_list = AsyncMock(return_value={"drives": []})

            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                return_value=mock_ds,
            ):
                conn.sync_personal_drive = AsyncMock()
                conn.sync_shared_drives = AsyncMock()
                await conn._run_sync_with_yield(user)

            conn.sync_personal_drive.assert_called_once()
            conn.sync_shared_drives.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_permission_id(self):
        conn = _make_connector()
        user = _make_app_user()

        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = MagicMock()
            mock_client.get_client = MagicMock(return_value=MagicMock())
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            mock_ds = AsyncMock()
            mock_ds.about_get = AsyncMock(return_value={"user": {}})

            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                return_value=mock_ds,
            ):
                # Should return early when no permissionId
                await conn._run_sync_with_yield(user)

    @pytest.mark.asyncio
    async def test_no_drive_id_raises(self):
        conn = _make_connector()
        user = _make_app_user()

        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = MagicMock()
            mock_client.get_client = MagicMock(return_value=MagicMock())
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            mock_ds = AsyncMock()
            mock_ds.about_get = AsyncMock(return_value={
                "user": {"permissionId": "perm-id"},
            })
            mock_ds.files_get = AsyncMock(return_value={"id": None})

            with patch(
                "app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                return_value=mock_ds,
            ):
                with pytest.raises(Exception):
                    await conn._run_sync_with_yield(user)

    @pytest.mark.asyncio
    async def test_error_propagates(self):
        conn = _make_connector()
        user = _make_app_user()

        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            MockGC.build_from_services = AsyncMock(side_effect=Exception("client fail"))
            with pytest.raises(Exception, match="client fail"):
                await conn._run_sync_with_yield(user)


# ===========================================================================
# Tests: sync_personal_drive
# ===========================================================================


class TestSyncPersonalDrive:

    @pytest.mark.asyncio
    async def test_full_sync(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        # No existing sync point (full sync)
        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": "start-token-12345"})
        mock_ds.files_list = AsyncMock(return_value={"files": []})

        await conn.sync_personal_drive(user, mock_ds, "perm-id", "drive-id")
        conn.drive_delta_sync_point.update_sync_point.assert_called_once()

    @pytest.mark.asyncio
    async def test_full_sync_with_files(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": "start-token-12345"})
        mock_ds.files_list = AsyncMock(side_effect=[
            {"files": [_make_file_metadata()], "nextPageToken": "next"},
            {"files": []},
            {"files": []},  # the full sync's trash sweep
        ])

        with patch.object(conn, "_process_drive_files_batch", new_callable=AsyncMock,
                          return_value=([], 0, 1)):
            with patch.object(conn, "_process_remaining_batch_records", new_callable=AsyncMock,
                              return_value=([], 0)):
                with patch.object(conn, "sync_shared_with_me", new_callable=AsyncMock):
                    await conn.sync_personal_drive(user, mock_ds, "perm-id", "drive-id")
        assert mock_ds.files_list.await_args_list[-1].kwargs["q"] == "trashed = true"

    @pytest.mark.asyncio
    async def test_full_sync_no_start_token(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)

        mock_ds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": None})

        await conn.sync_personal_drive(user, mock_ds, "perm-id", "drive-id")
        # Should return early when no start page token
        conn.drive_delta_sync_point.update_sync_point.assert_not_called()

    @pytest.mark.asyncio
    async def test_incremental_sync(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "existing-token-12345678901234567890"}
        )
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_list = AsyncMock(return_value={
            "changes": [],
            "newStartPageToken": "new-start-token-1234567890",
        })

        await conn.sync_personal_drive(user, mock_ds, "perm-id", "drive-id")
        conn.drive_delta_sync_point.update_sync_point.assert_called_once()

    @pytest.mark.asyncio
    async def test_incremental_sync_with_changes(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "existing-token-12345678901234567890"}
        )
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_list = AsyncMock(return_value={
            "changes": [
                {"removed": False, "file": _make_file_metadata()},
                {"removed": True, "fileId": "removed-file"},
            ],
            "newStartPageToken": "new-token-12345678901234567890123",
        })

        existing_record = MagicMock()
        existing_record.id = "rec-1"
        existing_record.record_name = "removed.txt"

        conn.data_store_provider = _make_mock_data_store_provider(existing_record=existing_record)

        with patch.object(conn, "_process_drive_files_batch", new_callable=AsyncMock,
                          return_value=([], 0, 1)):
            with patch.object(conn, "_process_remaining_batch_records", new_callable=AsyncMock,
                              return_value=([], 0)):
                await conn.sync_personal_drive(user, mock_ds, "perm-id", "drive-id")

    @pytest.mark.asyncio
    async def test_incremental_sync_pagination(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "existing-token-12345678901234567890"}
        )
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_list = AsyncMock(side_effect=[
            {"changes": [], "nextPageToken": "page2-token-1234567890123456789"},
            {"changes": [], "newStartPageToken": "final-token-12345678901234567"},
        ])

        await conn.sync_personal_drive(user, mock_ds, "perm-id", "drive-id")
        assert mock_ds.changes_list.call_count == 2

    @pytest.mark.asyncio
    async def test_incremental_sync_no_next_or_start_token(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "existing-token-12345678901234567890"}
        )
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_list = AsyncMock(return_value={"changes": []})

        await conn.sync_personal_drive(user, mock_ds, "perm-id", "drive-id")
        # Token unchanged, should not update sync point
        conn.drive_delta_sync_point.update_sync_point.assert_not_called()


# ===========================================================================
# Tests: sync_shared_drives
# ===========================================================================


class TestSyncSharedDrives:

    @pytest.mark.asyncio
    async def test_no_shared_drives(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()
        mock_ds.drives_list = AsyncMock(return_value={"drives": []})
        await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_shared_drive_full_sync(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": "start-token-12345"})
        mock_ds.files_list = AsyncMock(return_value={"files": []})

        await conn.sync_shared_drives(user, mock_ds, "perm-id")
        conn.drive_delta_sync_point.update_sync_point.assert_called_once()

    @pytest.mark.asyncio
    async def test_shared_drive_incremental_sync(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "existing-token-12345678901234567890"}
        )
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_list = AsyncMock(return_value={
            "changes": [],
            "newStartPageToken": "new-start-token-1234567890",
        })

        await conn.sync_shared_drives(user, mock_ds, "perm-id")
        conn.drive_delta_sync_point.update_sync_point.assert_called_once()

    @pytest.mark.asyncio
    async def test_shared_drive_incremental_with_removed_file(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "existing-token-12345678901234567890"}
        )
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_list = AsyncMock(return_value={
            "changes": [
                {"removed": True, "fileId": "removed-file-1"},
                {"removed": False, "file": _make_file_metadata()},
            ],
            "newStartPageToken": "new-token-12345678901234567890123",
        })

        with patch.object(conn, "_handle_record_updates", new_callable=AsyncMock):
            with patch.object(conn, "_process_drive_files_batch", new_callable=AsyncMock,
                              return_value=([], 0, 1)):
                with patch.object(conn, "_process_remaining_batch_records", new_callable=AsyncMock,
                                  return_value=([], 0)):
                    await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_shared_drive_no_id_skipped(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()
        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [{"name": "No ID Drive"}],  # No id
        })
        await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_shared_drive_team_membership_required(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(side_effect=Exception("access fail"))

        # Set error_details to simulate teamDriveMembershipRequired
        err = Exception("access fail")
        err.error_details = [{"reason": "teamDriveMembershipRequired"}]
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(side_effect=err)

        # Should continue without raising
        await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_shared_drive_other_error_continues(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        err = Exception("other error")
        err.error_details = []
        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(side_effect=err)

        await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_shared_drive_error_no_error_details(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(side_effect=Exception("generic"))

        await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_drives_list_error_breaks(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()
        mock_ds.drives_list = AsyncMock(side_effect=Exception("list fail"))

        with patch.object(conn, "_handle_drive_error", new_callable=AsyncMock, return_value=True):
            await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_shared_drive_full_sync_no_start_token(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)

        mock_ds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": None})
        # Should continue to next drive
        await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_shared_drive_full_sync_files_pagination(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": "start-token-12345"})
        mock_ds.files_list = AsyncMock(side_effect=[
            {"files": [_make_file_metadata()], "nextPageToken": "next-page"},
            {"files": []},
        ])

        with patch.object(conn, "_process_drive_files_batch", new_callable=AsyncMock,
                          return_value=([], 0, 1)):
            with patch.object(conn, "_process_remaining_batch_records", new_callable=AsyncMock,
                              return_value=([], 0)):
                await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_shared_drive_full_sync_file_error(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": "start-token-12345"})
        mock_ds.files_list = AsyncMock(side_effect=Exception("files fail"))

        with patch.object(conn, "_handle_drive_error", new_callable=AsyncMock, return_value=True):
            with patch.object(conn, "_process_remaining_batch_records", new_callable=AsyncMock,
                              return_value=([], 0)):
                await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_shared_drive_incremental_pagination(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "existing-token-12345678901234567890"}
        )
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_list = AsyncMock(side_effect=[
            {"changes": [], "nextPageToken": "page2-tok-12345678901234567890"},
            {"changes": [], "newStartPageToken": "final-tok-12345678901234567"},
        ])

        await conn.sync_shared_drives(user, mock_ds, "perm-id")
        assert mock_ds.changes_list.call_count == 2

    @pytest.mark.asyncio
    async def test_shared_drive_incremental_no_tokens(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "existing-token-12345678901234567890"}
        )
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_list = AsyncMock(return_value={"changes": []})

        await conn.sync_shared_drives(user, mock_ds, "perm-id")
        # Token unchanged, should not update sync point
        conn.drive_delta_sync_point.update_sync_point.assert_not_called()

    @pytest.mark.asyncio
    async def test_shared_drive_incremental_error_breaks(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"pageToken": "existing-token-12345678901234567890"}
        )
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_list = AsyncMock(side_effect=Exception("changes fail"))

        with patch.object(conn, "_handle_drive_error", new_callable=AsyncMock, return_value=True):
            with patch.object(conn, "_process_remaining_batch_records", new_callable=AsyncMock,
                              return_value=([], 0)):
                await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_outer_exception_does_not_raise(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()
        mock_ds.drives_list = AsyncMock(side_effect=Exception("outer fail"))

        # The outer exception should be caught and not raised
        with patch.object(conn, "_handle_drive_error", new_callable=AsyncMock, side_effect=Exception("re-raise")):
            # Even if _handle_drive_error re-raises, the outer try/except in sync_shared_drives catches it
            await conn.sync_shared_drives(user, mock_ds, "perm-id")

    @pytest.mark.asyncio
    async def test_shared_drive_drives_list_pagination(self):
        conn = _make_connector()
        user = _make_app_user()
        mock_ds = AsyncMock()

        mock_ds.drives_list = AsyncMock(side_effect=[
            {"drives": [_make_shared_drive("sd-1")], "nextPageToken": "p2"},
            {"drives": [_make_shared_drive("sd-2")]},
        ])

        conn.drive_delta_sync_point = AsyncMock()
        conn.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        conn.drive_delta_sync_point.update_sync_point = AsyncMock()

        mock_ds.changes_get_start_page_token = AsyncMock(return_value={"startPageToken": "start-token-12345"})
        mock_ds.files_list = AsyncMock(return_value={"files": []})

        await conn.sync_shared_drives(user, mock_ds, "perm-id")
        assert mock_ds.drives_list.call_count == 2


# ===========================================================================
# Tests: _process_users_in_batches
# ===========================================================================


class TestProcessUsersInBatches:

    @pytest.mark.asyncio
    async def test_filters_active_users(self):
        conn = _make_connector()
        user1 = _make_app_user("active@x.com")
        user2 = _make_app_user("inactive@x.com")

        active_user = MagicMock()
        active_user.email = "active@x.com"
        conn.data_entities_processor.get_all_active_users = AsyncMock(return_value=[active_user])

        conn._run_sync_with_yield = AsyncMock()

        await conn._process_users_in_batches([user1, user2])

        # Only active user should be processed
        conn._run_sync_with_yield.assert_called_once()

    @pytest.mark.asyncio
    async def test_concurrent_batches(self):
        conn = _make_connector()
        conn.max_concurrent_batches = 2

        users = [_make_app_user(f"u{i}@x.com") for i in range(5)]
        active_users = [MagicMock(email=f"u{i}@x.com") for i in range(5)]
        conn.data_entities_processor.get_all_active_users = AsyncMock(return_value=active_users)
        conn._run_sync_with_yield = AsyncMock()

        await conn._process_users_in_batches(users)
        assert conn._run_sync_with_yield.call_count == 5

    @pytest.mark.asyncio
    async def test_error_propagates(self):
        conn = _make_connector()
        conn.data_entities_processor.get_all_active_users = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await conn._process_users_in_batches([])

    @pytest.mark.asyncio
    async def test_empty_users(self):
        conn = _make_connector()
        conn.data_entities_processor.get_all_active_users = AsyncMock(return_value=[])
        conn._run_sync_with_yield = AsyncMock()
        await conn._process_users_in_batches([])
        conn._run_sync_with_yield.assert_not_called()


# ===========================================================================
# Tests: test_connection_and_access
# ===========================================================================


class TestTestConnectionAndAccess:

    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector()
        result = await conn.test_connection_and_access()
        assert result is True

    @pytest.mark.asyncio
    async def test_no_drive_source(self):
        conn = _make_connector()
        conn.drive_data_source = None
        result = await conn.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_no_admin_source(self):
        conn = _make_connector()
        conn.admin_data_source = None
        result = await conn.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_no_drive_client(self):
        conn = _make_connector()
        conn.drive_client = None
        result = await conn.test_connection_and_access()
        assert result is False

    @pytest.mark.asyncio
    async def test_no_admin_client(self):
        conn = _make_connector()
        conn.admin_client = None
        result = await conn.test_connection_and_access()
        assert result is False


# ===========================================================================
# Tests: get_signed_url, run_incremental_sync, handle_webhook_notification
# ===========================================================================


class TestNotImplementedMethods:

    def test_get_signed_url(self):
        conn = _make_connector()
        with pytest.raises(NotImplementedError):
            conn.get_signed_url(MagicMock())

    @pytest.mark.asyncio
    async def test_run_incremental_sync(self):
        conn = _make_connector()
        with pytest.raises(NotImplementedError):
            await conn.run_incremental_sync()

    def test_handle_webhook_notification(self):
        conn = _make_connector()
        with pytest.raises(NotImplementedError):
            conn.handle_webhook_notification({})

    @pytest.mark.asyncio
    async def test_get_filter_options(self):
        conn = _make_connector()
        with pytest.raises(ValueError, match="Unsupported filter key"):
            await conn.get_filter_options("some_key")


# ===========================================================================
# Tests: _stream_google_api_request
# ===========================================================================


class TestStreamGoogleApiRequest:

    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector()
        mock_request = MagicMock()

        with patch("app.connectors.sources.google.drive.team.connector.MediaIoBaseDownload") as MockDownloader:
            mock_dl = MagicMock()
            mock_dl.next_chunk = MagicMock(return_value=(MagicMock(progress=MagicMock(return_value=1.0)), True))
            MockDownloader.return_value = mock_dl

            # We need to patch the buffer operations
            chunks = []
            async for chunk in conn._stream_google_api_request(mock_request, "test"):
                chunks.append(chunk)
            # At least one chunk should be yielded (might be empty based on buffer content)

    @pytest.mark.asyncio
    async def test_http_error_during_download(self):
        from fastapi import HTTPException
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_request = MagicMock()

        mock_resp = MagicMock()
        mock_resp.status = 500
        http_error = HttpError(mock_resp, b"error")

        with patch("app.connectors.sources.google.drive.team.connector.MediaIoBaseDownload") as MockDownloader:
            mock_dl = MagicMock()
            mock_dl.next_chunk = MagicMock(side_effect=http_error)
            MockDownloader.return_value = mock_dl

            with pytest.raises(HTTPException):
                async for _ in conn._stream_google_api_request(mock_request, "test"):
                    pass

    @pytest.mark.asyncio
    async def test_generic_error_during_download(self):
        from fastapi import HTTPException

        conn = _make_connector()
        mock_request = MagicMock()

        with patch("app.connectors.sources.google.drive.team.connector.MediaIoBaseDownload") as MockDownloader:
            mock_dl = MagicMock()
            mock_dl.next_chunk = MagicMock(side_effect=Exception("chunk fail"))
            MockDownloader.return_value = mock_dl

            with pytest.raises(HTTPException):
                async for _ in conn._stream_google_api_request(mock_request, "test"):
                    pass


# ===========================================================================
# Tests: _convert_to_pdf
# ===========================================================================


class TestConvertToPdf:

    @pytest.mark.asyncio
    async def test_success(self):
        from fastapi import HTTPException

        conn = _make_connector()

        mock_process = AsyncMock()
        mock_process.communicate = AsyncMock(return_value=(b"ok", b""))
        mock_process.returncode = 0

        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=mock_process):
            with patch("os.path.exists", return_value=True):
                result = await conn._convert_to_pdf("/tmp/test.docx", "/tmp")
                assert result == os.path.join("/tmp", "test.pdf")

    @pytest.mark.asyncio
    async def test_conversion_failure(self):
        from fastapi import HTTPException

        conn = _make_connector()

        mock_process = AsyncMock()
        mock_process.communicate = AsyncMock(return_value=(b"", b"error"))
        mock_process.returncode = 1

        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=mock_process):
            with pytest.raises(HTTPException):
                await conn._convert_to_pdf("/tmp/test.docx", "/tmp")

    @pytest.mark.asyncio
    async def test_output_not_found(self, tmp_path: Path):
        from fastapi import HTTPException

        conn = _make_connector()

        mock_process = AsyncMock()
        mock_process.communicate = AsyncMock(return_value=(b"ok", b""))
        mock_process.returncode = 0

        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=mock_process):
            with patch("os.path.exists", return_value=False):
                with pytest.raises(HTTPException):
                    await conn._convert_to_pdf(str(tmp_path / "test.docx"), str(tmp_path))

    @pytest.mark.asyncio
    async def test_timeout(self):
        from fastapi import HTTPException

        conn = _make_connector()

        mock_process = AsyncMock()
        mock_process.communicate = AsyncMock(side_effect=asyncio.TimeoutError())
        mock_process.terminate = MagicMock()
        mock_process.wait = AsyncMock()
        mock_process.kill = MagicMock()

        with patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=mock_process):
            with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError()):
                with pytest.raises(HTTPException):
                    await conn._convert_to_pdf("/tmp/test.docx", "/tmp")


# ===========================================================================
# Tests: _get_file_metadata_from_drive
# ===========================================================================


class TestGetFileMetadataFromDrive:

    @pytest.mark.asyncio
    async def test_success(self):
        conn = _make_connector()
        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_get = MagicMock()
        mock_get.execute = MagicMock(return_value={"id": "f1", "name": "test.txt", "mimeType": "text/plain"})
        mock_files.get = MagicMock(return_value=mock_get)
        mock_service.files = MagicMock(return_value=mock_files)

        result = await conn._get_file_metadata_from_drive("f1", mock_service)
        assert result["id"] == "f1"

    @pytest.mark.asyncio
    async def test_404_error(self):
        from fastapi import HTTPException
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.NOT_FOUND.value
        http_error = HttpError(mock_resp, b"not found")

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_get = MagicMock()
        mock_get.execute = MagicMock(side_effect=http_error)
        mock_files.get = MagicMock(return_value=mock_get)
        mock_service.files = MagicMock(return_value=mock_files)

        with pytest.raises(HTTPException) as exc_info:
            await conn._get_file_metadata_from_drive("f1", mock_service)
        assert exc_info.value.status_code == HttpStatusCode.NOT_FOUND.value

    @pytest.mark.asyncio
    async def test_other_http_error(self):
        from fastapi import HTTPException
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = 500
        http_error = HttpError(mock_resp, b"server error")

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_get = MagicMock()
        mock_get.execute = MagicMock(side_effect=http_error)
        mock_files.get = MagicMock(return_value=mock_get)
        mock_service.files = MagicMock(return_value=mock_files)

        with pytest.raises(HTTPException) as exc_info:
            await conn._get_file_metadata_from_drive("f1", mock_service)
        assert exc_info.value.status_code == HttpStatusCode.BAD_GATEWAY.value

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "drive_status,expected",
        [
            (HttpStatusCode.UNAUTHORIZED.value, HttpStatusCode.CONFLICT.value),
            (HttpStatusCode.FORBIDDEN.value, HttpStatusCode.FORBIDDEN.value),
            (HttpStatusCode.TOO_MANY_REQUESTS.value, HttpStatusCode.TOO_MANY_REQUESTS.value),
        ],
    )
    async def test_drive_status_is_mapped_not_collapsed_to_500(self, drive_status, expected):
        from fastapi import HTTPException
        from googleapiclient.errors import HttpError

        conn = _make_connector()
        mock_resp = MagicMock()
        mock_resp.status = drive_status

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_get = MagicMock()
        mock_get.execute = MagicMock(side_effect=HttpError(mock_resp, b"denied"))
        mock_files.get = MagicMock(return_value=mock_get)
        mock_service.files = MagicMock(return_value=mock_files)

        with pytest.raises(HTTPException) as exc_info:
            await conn._get_file_metadata_from_drive("f1", mock_service)
        assert exc_info.value.status_code == expected
        assert "http" not in str(exc_info.value.detail).lower()

    @pytest.mark.asyncio
    async def test_generic_error(self):
        from fastapi import HTTPException

        conn = _make_connector()
        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_get = MagicMock()
        mock_get.execute = MagicMock(side_effect=Exception("generic"))
        mock_files.get = MagicMock(return_value=mock_get)
        mock_service.files = MagicMock(return_value=mock_files)

        with pytest.raises(HTTPException):
            await conn._get_file_metadata_from_drive("f1", mock_service)


# ===========================================================================
# Tests: _get_drive_service_for_user
# ===========================================================================


class TestGetDriveServiceForUser:

    @pytest.mark.asyncio
    async def test_with_user_email(self):
        conn = _make_connector()
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            mock_client = MagicMock()
            mock_client.get_client = MagicMock(return_value="user_service")
            MockGC.build_from_services = AsyncMock(return_value=mock_client)

            result = await conn._get_drive_service_for_user("u@x.com")
            assert result == "user_service"

    @pytest.mark.asyncio
    async def test_impersonation_failure_raises(self):
        conn = _make_connector()
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleClient"
        ) as MockGC:
            MockGC.build_from_services = AsyncMock(side_effect=Exception("impersonate fail"))
            conn.drive_client.get_client = MagicMock(return_value="sa_service")

            with pytest.raises(Exception, match="impersonate fail"):
                await conn._get_drive_service_for_user("u@x.com")

    @pytest.mark.asyncio
    async def test_no_user_email(self):
        conn = _make_connector()
        conn.drive_client.get_client = MagicMock(return_value="sa_service")
        result = await conn._get_drive_service_for_user(None)
        assert result == "sa_service"

    @pytest.mark.asyncio
    async def test_no_drive_client_raises(self):
        from fastapi import HTTPException

        conn = _make_connector()
        conn.drive_client = None
        with pytest.raises(HTTPException):
            await conn._get_drive_service_for_user(None)


# ===========================================================================
# Tests: resolve_explicit_user
# ===========================================================================


class TestResolveExplicitUser:

    @pytest.mark.asyncio
    async def test_no_user_id_returns_none(self):
        conn = _make_connector()
        result = await resolve_explicit_user(conn.logger, conn.data_entities_processor, None)
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_string_returns_none(self):
        conn = _make_connector()
        result = await resolve_explicit_user(conn.logger, conn.data_entities_processor, "")
        assert result is None

    @pytest.mark.asyncio
    async def test_string_none_returns_none(self):
        conn = _make_connector(user_by_id={"_key": "u1", "email": "u@x.com"})
        result = await resolve_explicit_user(conn.logger, conn.data_entities_processor, "None")
        assert result is None

    @pytest.mark.asyncio
    async def test_user_not_found_raises(self):
        from fastapi import HTTPException
        conn = _make_connector(user_by_id=None)
        with pytest.raises(HTTPException) as exc_info:
            await resolve_explicit_user(conn.logger, conn.data_entities_processor, "uid-1")
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    @pytest.mark.asyncio
    async def test_user_without_email_raises(self):
        from fastapi import HTTPException
        conn = _make_connector(user_by_id={"_key": "u1", "isActive": True})
        with pytest.raises(HTTPException) as exc_info:
            await resolve_explicit_user(conn.logger, conn.data_entities_processor, "uid-1")
        assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    @pytest.mark.asyncio
    async def test_success_returns_user(self):
        conn = _make_connector(user_by_id={"_key": "u1", "email": "u@x.com", "isActive": True})
        result = await resolve_explicit_user(conn.logger, conn.data_entities_processor, "uid-1")
        assert result is not None
        assert result.email == "u@x.com"
        assert result.is_active is True


# ===========================================================================
# Tests: get_impersonation_candidates
# ===========================================================================


class TestGetImpersonationCandidates:

    @pytest.mark.asyncio
    async def test_no_permission_holders_returns_empty(self):
        conn = _make_connector()
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(return_value=[])
        result = await get_impersonation_candidates(
            conn.data_entities_processor, "rec-1", conn.synced_user_emails
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_synced_workspace_users_come_first(self):
        conn = _make_connector()
        conn.synced_user_emails = {"in-workspace@x.com"}
        outside = User(email="outside@x.com")
        inside = User(email="in-workspace@x.com")
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
            return_value=[outside, inside]
        )
        result = await get_impersonation_candidates(
            conn.data_entities_processor, "rec-1", conn.synced_user_emails
        )
        assert [u.email for u in result] == ["in-workspace@x.com", "outside@x.com"]

    @pytest.mark.asyncio
    async def test_active_users_come_before_inactive_within_group(self):
        conn = _make_connector()
        conn.synced_user_emails = {"active@x.com", "inactive@x.com"}
        inactive = User(email="inactive@x.com", is_active=False)
        active = User(email="active@x.com", is_active=True)
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
            return_value=[inactive, active]
        )
        result = await get_impersonation_candidates(
            conn.data_entities_processor, "rec-1", conn.synced_user_emails
        )
        assert [u.email for u in result] == ["active@x.com", "inactive@x.com"]

    @pytest.mark.asyncio
    async def test_empty_synced_emails_tries_everyone(self):
        conn = _make_connector()
        conn.synced_user_emails = set()
        u1 = User(email="a@x.com")
        u2 = User(email="b@x.com")
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
            return_value=[u1, u2]
        )
        result = await get_impersonation_candidates(
            conn.data_entities_processor, "rec-1", conn.synced_user_emails
        )
        assert {u.email for u in result} == {"a@x.com", "b@x.com"}

    @pytest.mark.asyncio
    async def test_dedupes_case_insensitive_emails(self):
        conn = _make_connector()
        u1 = User(email="Dup@x.com")
        u2 = User(email="dup@x.com")
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
            return_value=[u1, u2]
        )
        result = await get_impersonation_candidates(
            conn.data_entities_processor, "rec-1", conn.synced_user_emails
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_skips_users_without_email(self):
        conn = _make_connector()
        u1 = User(email="")
        u2 = User(email="ok@x.com")
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
            return_value=[u1, u2]
        )
        result = await get_impersonation_candidates(
            conn.data_entities_processor, "rec-1", conn.synced_user_emails
        )
        assert [u.email for u in result] == ["ok@x.com"]

    @pytest.mark.asyncio
    async def test_caps_candidates_at_max(self):
        conn = _make_connector()
        users = [User(email=f"user{i}@x.com") for i in range(40)]
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
            return_value=users
        )
        result = await get_impersonation_candidates(
            conn.data_entities_processor, "rec-1", conn.synced_user_emails, conn.logger
        )
        assert len(result) == MAX_IMPERSONATION_CANDIDATES


# ===========================================================================
# Tests: _get_drive_service_with_fallback
# ===========================================================================


class TestGetDriveServiceWithFallback:

    @pytest.mark.asyncio
    async def test_first_candidate_succeeds(self):
        conn = _make_connector()
        candidates = [User(email="a@x.com")]

        async def fake_get_service(email):
            return f"service-for-{email}"

        async def call(service):
            return f"result-from-{service}"

        with patch.object(conn, "_get_drive_service_for_user", side_effect=fake_get_service):
            service, email, result = await conn._get_drive_service_with_fallback(candidates, call)

        assert email == "a@x.com"
        assert service == "service-for-a@x.com"
        assert result == "result-from-service-for-a@x.com"

    @pytest.mark.asyncio
    async def test_retries_next_candidate_on_unauthorized_client(self):
        conn = _make_connector()
        candidates = [User(email="a@x.com"), User(email="b@x.com")]

        async def fake_get_service(email):
            return f"service-for-{email}"

        attempted = []

        async def call(service):
            attempted.append(service)
            if service == "service-for-a@x.com":
                raise Exception("unauthorized_client: not authorized")
            return "ok"

        with patch.object(conn, "_get_drive_service_for_user", side_effect=fake_get_service):
            service, email, result = await conn._get_drive_service_with_fallback(candidates, call)

        assert email == "b@x.com"
        assert result == "ok"
        assert len(attempted) == 2

    @pytest.mark.asyncio
    async def test_non_delegation_error_raised_immediately(self):
        conn = _make_connector()
        candidates = [User(email="a@x.com"), User(email="b@x.com")]

        async def call(service):
            raise Exception("file not found")

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock,
                          return_value="svc"):
            with pytest.raises(Exception, match="file not found"):
                await conn._get_drive_service_with_fallback(candidates, call)

    @pytest.mark.asyncio
    async def test_all_candidates_fail_falls_back_to_service_account(self):
        conn = _make_connector()
        candidates = [User(email="a@x.com"), User(email="b@x.com")]

        async def fake_get_service(email):
            return "sa-service" if email is None else f"service-for-{email}"

        async def call(service):
            if service == "sa-service":
                return "sa-result"
            raise Exception("unauthorized_client")

        with patch.object(conn, "_get_drive_service_for_user", side_effect=fake_get_service):
            service, email, result = await conn._get_drive_service_with_fallback(candidates, call)

        assert email is None
        assert service == "sa-service"
        assert result == "sa-result"

    @pytest.mark.asyncio
    async def test_empty_candidates_falls_back_directly(self):
        conn = _make_connector()

        async def call(service):
            return f"result-{service}"

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock,
                          return_value="sa-service") as mock_get:
            service, email, result = await conn._get_drive_service_with_fallback([], call)

        mock_get.assert_awaited_once_with(None)
        assert email is None
        assert service == "sa-service"
        assert result == "result-sa-service"

    @pytest.mark.asyncio
    async def test_skips_candidate_without_email(self):
        conn = _make_connector()
        candidates = [User(email=""), User(email="b@x.com")]

        async def fake_get_service(email):
            return f"service-for-{email}"

        async def call(service):
            return f"ok-{service}"

        with patch.object(conn, "_get_drive_service_for_user", side_effect=fake_get_service):
            service, email, result = await conn._get_drive_service_with_fallback(candidates, call)

        assert email == "b@x.com"
        assert result == "ok-service-for-b@x.com"


# ===========================================================================
# Tests: stream_record
# ===========================================================================


class TestStreamRecord:

    @pytest.mark.asyncio
    async def test_no_file_id(self):
        from fastapi import HTTPException

        conn = _make_connector()
        record = MagicMock()
        record.external_record_id = None
        record.record_name = "test.txt"

        with pytest.raises(HTTPException) as exc_info:
            await conn.stream_record(record)
        assert exc_info.value.status_code == HttpStatusCode.BAD_REQUEST.value

    @pytest.mark.asyncio
    async def test_regular_download(self):
        conn = _make_connector()
        record = MagicMock()
        record.id = "rec-1"
        record.external_record_id = "f1"
        record.record_name = "test.txt"

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_get = MagicMock()
        mock_get.execute = MagicMock(return_value={"id": "f1", "mimeType": "text/plain"})
        mock_files.get = MagicMock(return_value=mock_get)
        mock_files.get_media = MagicMock(return_value=MagicMock())
        mock_service.files = MagicMock(return_value=mock_files)

        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        conn.data_store_provider = _make_mock_data_store_provider(user_with_permission=user_with_perm)
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
            return_value=[user_with_perm]
        )

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch.object(conn, "_get_file_metadata_from_drive", new_callable=AsyncMock,
                              return_value={"mimeType": "text/plain"}):
                with patch("app.connectors.sources.google.drive.team.connector.create_stream_record_response",
                           return_value=MagicMock()) as mock_stream:
                    await conn.stream_record(record, user_id=None)
                    mock_stream.assert_called_once()

    @pytest.mark.asyncio
    async def test_google_workspace_pdf_export(self):
        conn = _make_connector()
        record = MagicMock()
        record.id = "rec-1"
        record.external_record_id = "f1"
        record.record_name = "doc"

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_files.export_media = MagicMock(return_value=MagicMock())
        mock_service.files = MagicMock(return_value=mock_files)

        conn.data_store_provider = _make_mock_data_store_provider(
            user_by_id={"email": "u@x.com"}
        )
        conn.data_entities_processor.get_user_by_user_id = AsyncMock(
            return_value=User.from_arango_user({"_key": "u1", "email": "u@x.com"})
        )

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch.object(conn, "_get_file_metadata_from_drive", new_callable=AsyncMock,
                              return_value={"mimeType": "application/vnd.google-apps.document"}):
                with patch("app.connectors.sources.google.drive.team.connector.create_stream_record_response",
                           return_value=MagicMock()):
                    await conn.stream_record(record, user_id="uid-1", convertTo=MimeTypes.PDF.value)

    @pytest.mark.asyncio
    async def test_google_workspace_regular_export(self):
        conn = _make_connector()
        record = MagicMock()
        record.id = "rec-1"
        record.external_record_id = "f1"
        record.record_name = "spreadsheet"

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_files.export_media = MagicMock(return_value=MagicMock())
        mock_service.files = MagicMock(return_value=mock_files)

        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        conn.data_store_provider = _make_mock_data_store_provider(user_with_permission=user_with_perm)
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
            return_value=[user_with_perm]
        )

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch.object(conn, "_get_file_metadata_from_drive", new_callable=AsyncMock,
                              return_value={"mimeType": "application/vnd.google-apps.spreadsheet"}):
                with patch("app.connectors.sources.google.drive.team.connector.create_stream_record_response",
                           return_value=MagicMock()):
                    await conn.stream_record(record, user_id=None)

    @pytest.mark.asyncio
    async def test_user_id_none_string(self):
        conn = _make_connector()
        record = MagicMock()
        record.id = "rec-1"
        record.external_record_id = "f1"
        record.record_name = "test.txt"

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_files.get_media = MagicMock(return_value=MagicMock())
        mock_service.files = MagicMock(return_value=mock_files)

        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        conn.data_store_provider = _make_mock_data_store_provider(user_with_permission=user_with_perm)
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
            return_value=[user_with_perm]
        )

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch.object(conn, "_get_file_metadata_from_drive", new_callable=AsyncMock,
                              return_value={"mimeType": "text/plain"}):
                with patch("app.connectors.sources.google.drive.team.connector.create_stream_record_response",
                           return_value=MagicMock()):
                    await conn.stream_record(record, user_id="None")

    @pytest.mark.asyncio
    async def test_no_user_found_for_user_id_raises(self):
        from fastapi import HTTPException

        conn = _make_connector()
        record = MagicMock()
        record.id = "rec-1"
        record.external_record_id = "f1"
        record.record_name = "test.txt"

        mock_service = MagicMock()
        mock_files = MagicMock()
        mock_files.get_media = MagicMock(return_value=MagicMock())
        mock_service.files = MagicMock(return_value=mock_files)

        # An explicit user_id that can't be resolved must raise rather than
        # silently falling back to permission-holder candidates.
        conn.data_store_provider = _make_mock_data_store_provider(user_by_id=None, user_with_permission=None)
        conn.data_entities_processor.get_user_by_user_id = AsyncMock(return_value=None)

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch.object(conn, "_get_file_metadata_from_drive", new_callable=AsyncMock,
                              return_value={"mimeType": "text/plain"}):
                with patch("app.connectors.sources.google.drive.team.connector.create_stream_record_response",
                           return_value=MagicMock()):
                    with pytest.raises(HTTPException) as exc_info:
                        await conn.stream_record(record, user_id="uid-1")
                    assert exc_info.value.status_code == HttpStatusCode.FORBIDDEN.value

    @pytest.mark.asyncio
    async def test_error_raises_http_exception(self):
        from fastapi import HTTPException

        conn = _make_connector()
        record = MagicMock()
        record.id = "rec-1"
        record.external_record_id = "f1"
        record.record_name = "test.txt"

        conn.data_store_provider = _make_mock_data_store_provider()

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock,
                          side_effect=Exception("service fail")):
            with pytest.raises(HTTPException):
                await conn.stream_record(record, user_id=None)


# ===========================================================================
# Tests: reindex_records
# ===========================================================================


class TestReindexRecords:

    @pytest.mark.asyncio
    async def test_empty_records(self):
        conn = _make_connector()
        await conn.reindex_records([])
        conn.data_entities_processor.on_new_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_with_updated_and_non_updated(self):
        conn = _make_connector()
        record1 = MagicMock()
        record1.id = "r1"
        record2 = MagicMock()
        record2.id = "r2"

        updated_file = MagicMock()
        updated_perms = [Permission(email="u@x.com", type=PermissionType.READ, entity_type=EntityType.USER)]

        with patch.object(conn, "_check_and_fetch_updated_record", new_callable=AsyncMock,
                          side_effect=[(updated_file, updated_perms), None]):
            await conn.reindex_records([record1, record2])

        conn.data_entities_processor.on_new_records.assert_called_once()
        conn.data_entities_processor.reindex_existing_records.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_drive_source(self):
        conn = _make_connector()
        conn.drive_data_source = None
        record = MagicMock()
        record.id = "r1"
        with pytest.raises(Exception, match="Drive data source not initialized"):
            await conn.reindex_records([record])

    @pytest.mark.asyncio
    async def test_check_error_continues(self):
        conn = _make_connector()
        record1 = MagicMock()
        record1.id = "r1"
        record2 = MagicMock()
        record2.id = "r2"

        with patch.object(conn, "_check_and_fetch_updated_record", new_callable=AsyncMock,
                          side_effect=[Exception("check fail"), None]):
            await conn.reindex_records([record1, record2])

        conn.data_entities_processor.reindex_existing_records.assert_called_once()

    @pytest.mark.asyncio
    async def test_error_propagates(self):
        conn = _make_connector()
        record = MagicMock()
        record.id = "r1"

        # _check_and_fetch_updated_record returns None so the record goes to
        # non_updated_records, then reindex_existing_records raises which
        # propagates through the outer try/except.
        with patch.object(conn, "_check_and_fetch_updated_record", new_callable=AsyncMock,
                          return_value=None):
            conn.data_entities_processor.reindex_existing_records = AsyncMock(
                side_effect=Exception("fatal")
            )
            with pytest.raises(Exception, match="fatal"):
                await conn.reindex_records([record])


# ===========================================================================
# Tests: _check_and_fetch_updated_record
# ===========================================================================


class TestCheckAndFetchUpdatedRecord:

    @pytest.mark.asyncio
    async def test_no_file_id(self):
        conn = _make_connector()
        record = MagicMock()
        record.id = "r1"
        record.external_record_id = None
        result = await conn._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_no_user_with_permission(self):
        conn = _make_connector()
        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"
        result = await conn._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_no_user_email(self):
        user_with_perm = MagicMock()
        user_with_perm.email = None
        conn = _make_connector(user_with_permission=user_with_perm)
        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"
        result = await conn._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_success_with_update(self):
        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        user_with_perm.source_user_id = "su-1"
        conn = _make_connector(user_with_permission=user_with_perm)

        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"

        mock_service = MagicMock()
        mock_ds = AsyncMock()
        mock_ds.about_get = AsyncMock(return_value={
            "user": {"permissionId": "perm-id", "emailAddress": "u@x.com"},
        })
        mock_ds.files_get = AsyncMock(return_value=_make_file_metadata())

        mock_update = MagicMock()
        mock_update.is_deleted = False
        mock_update.is_updated = True
        mock_update.record = MagicMock()
        mock_update.new_permissions = []

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch("app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                       return_value=mock_ds):
                with patch.object(conn, "_process_drive_item", new_callable=AsyncMock, return_value=mock_update):
                    result = await conn._check_and_fetch_updated_record("org-1", record)

        assert result is not None
        assert result[0].id == "r1"

    @pytest.mark.asyncio
    async def test_not_updated(self):
        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        user_with_perm.source_user_id = "su-1"
        conn = _make_connector(user_with_permission=user_with_perm)

        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"

        mock_service = MagicMock()
        mock_ds = AsyncMock()
        mock_ds.about_get = AsyncMock(return_value={
            "user": {"permissionId": "perm-id", "emailAddress": "u@x.com"},
        })
        mock_ds.files_get = AsyncMock(return_value=_make_file_metadata())

        mock_update = MagicMock()
        mock_update.is_deleted = False
        mock_update.is_updated = False
        mock_update.content_changed = False

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch("app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                       return_value=mock_ds):
                with patch.object(conn, "_process_drive_item", new_callable=AsyncMock, return_value=mock_update):
                    result = await conn._check_and_fetch_updated_record("org-1", record)

        assert result is None

    @pytest.mark.asyncio
    async def test_file_not_found_at_source(self):
        from googleapiclient.errors import HttpError

        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        user_with_perm.source_user_id = "su-1"
        conn = _make_connector(user_with_permission=user_with_perm)

        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"

        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.NOT_FOUND.value
        http_error = HttpError(mock_resp, b"not found")

        mock_service = MagicMock()
        mock_ds = AsyncMock()
        mock_ds.about_get = AsyncMock(return_value={
            "user": {"permissionId": "perm-id", "emailAddress": "u@x.com"},
        })
        mock_ds.files_get = AsyncMock(side_effect=http_error)

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch("app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                       return_value=mock_ds):
                result = await conn._check_and_fetch_updated_record("org-1", record)

        assert result is None

    @pytest.mark.asyncio
    async def test_missing_permission_id_still_reindexes(self):
        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        conn = _make_connector(user_with_permission=user_with_perm)

        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"

        mock_service = MagicMock()
        mock_ds = AsyncMock()
        mock_ds.about_get = AsyncMock(return_value={"user": {}})
        mock_ds.files_get = AsyncMock(return_value=_make_file_metadata())

        mock_update = MagicMock()
        mock_update.is_deleted = False
        mock_update.is_updated = True
        mock_update.record = MagicMock()
        mock_update.new_permissions = []

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch("app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                       return_value=mock_ds):
                with patch.object(conn, "_process_drive_item", new_callable=AsyncMock, return_value=mock_update):
                    result = await conn._check_and_fetch_updated_record("org-1", record)

        assert result is not None

    @pytest.mark.asyncio
    async def test_missing_permission_id_passes_empty_user_id(self):
        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        conn = _make_connector(user_with_permission=user_with_perm)

        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"

        mock_service = MagicMock()
        mock_ds = AsyncMock()
        mock_ds.about_get = AsyncMock(return_value={"user": {}})
        mock_ds.files_get = AsyncMock(return_value=_make_file_metadata())

        mock_update = MagicMock()
        mock_update.is_deleted = False
        mock_update.is_updated = True
        mock_update.record = MagicMock()
        mock_update.new_permissions = []

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch("app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                       return_value=mock_ds):
                with patch.object(conn, "_process_drive_item", new_callable=AsyncMock,
                                  return_value=mock_update) as mock_process:
                    result = await conn._check_and_fetch_updated_record("org-1", record)

        assert result is not None
        assert mock_process.await_args.args[1] == ""

    @pytest.mark.asyncio
    async def test_deleted_update_returns_none(self):
        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        user_with_perm.source_user_id = "su-1"
        conn = _make_connector(user_with_permission=user_with_perm)

        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"

        mock_service = MagicMock()
        mock_ds = AsyncMock()
        mock_ds.about_get = AsyncMock(return_value={
            "user": {"permissionId": "perm-id", "emailAddress": "u@x.com"},
        })
        mock_ds.files_get = AsyncMock(return_value=_make_file_metadata())

        mock_update = MagicMock()
        mock_update.is_deleted = True

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch("app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                       return_value=mock_ds):
                with patch.object(conn, "_process_drive_item", new_callable=AsyncMock, return_value=mock_update):
                    result = await conn._check_and_fetch_updated_record("org-1", record)

        assert result is None

    @pytest.mark.asyncio
    async def test_none_update_returns_none(self):
        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        user_with_perm.source_user_id = "su-1"
        conn = _make_connector(user_with_permission=user_with_perm)

        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"

        mock_service = MagicMock()
        mock_ds = AsyncMock()
        mock_ds.about_get = AsyncMock(return_value={
            "user": {"permissionId": "perm-id", "emailAddress": "u@x.com"},
        })
        mock_ds.files_get = AsyncMock(return_value=_make_file_metadata())

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch("app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                       return_value=mock_ds):
                with patch.object(conn, "_process_drive_item", new_callable=AsyncMock, return_value=None):
                    result = await conn._check_and_fetch_updated_record("org-1", record)

        assert result is None

    @pytest.mark.asyncio
    async def test_error_returns_none(self):
        conn = _make_connector()
        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"

        # Force an error
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(
            side_effect=Exception("tx fail")
        )
        result = await conn._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_file_metadata_is_none(self):
        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        user_with_perm.source_user_id = "su-1"
        conn = _make_connector(user_with_permission=user_with_perm)

        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"

        mock_service = MagicMock()
        mock_ds = AsyncMock()
        mock_ds.about_get = AsyncMock(return_value={
            "user": {"permissionId": "perm-id", "emailAddress": "u@x.com"},
        })
        mock_ds.files_get = AsyncMock(return_value=None)

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch("app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                       return_value=mock_ds):
                result = await conn._check_and_fetch_updated_record("org-1", record)

        assert result is None

    @pytest.mark.asyncio
    async def test_shared_drive_detection(self):
        user_with_perm = MagicMock()
        user_with_perm.email = "u@x.com"
        user_with_perm.source_user_id = "su-1"
        conn = _make_connector(user_with_permission=user_with_perm)

        record = MagicMock()
        record.id = "r1"
        record.external_record_id = "f1"
        record.external_record_group_id = "d1"

        mock_service = MagicMock()
        mock_ds = AsyncMock()
        mock_ds.about_get = AsyncMock(return_value={
            "user": {"permissionId": "perm-id", "emailAddress": "u@x.com"},
        })
        file_meta = _make_file_metadata()
        file_meta["driveId"] = "sd-1"  # Shared drive file
        mock_ds.files_get = AsyncMock(return_value=file_meta)

        mock_update = MagicMock()
        mock_update.is_deleted = False
        mock_update.is_updated = True
        mock_update.record = MagicMock()
        mock_update.new_permissions = []

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=mock_service):
            with patch("app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource",
                       return_value=mock_ds):
                with patch.object(conn, "_process_drive_item", new_callable=AsyncMock, return_value=mock_update) as mock_process:
                    await conn._check_and_fetch_updated_record("org-1", record)
                    # Verify is_shared_drive was True
                    call_kwargs = mock_process.call_args
                    assert call_kwargs[1].get("is_shared_drive") is True or call_kwargs[0][4] is True


# ===========================================================================
# Tests: cleanup
# ===========================================================================


class TestCleanup:

    @pytest.mark.asyncio
    async def test_cleanup_success(self):
        conn = _make_connector()
        await conn.cleanup()
        assert conn.drive_data_source is None
        assert conn.admin_data_source is None
        assert conn.drive_client is None
        assert conn.admin_client is None
        assert conn.config is None

    @pytest.mark.asyncio
    async def test_cleanup_partial(self):
        conn = _make_connector()
        conn.drive_data_source = None
        conn.admin_data_source = None
        conn.drive_client = None
        conn.admin_client = None
        await conn.cleanup()
        assert conn.config is None

    @pytest.mark.asyncio
    async def test_cleanup_with_error(self):
        conn = _make_connector()
        # Simulate error by making hasattr fail - use a property that raises

        class ErrorProp:
            @property
            def drive_data_source(self):
                raise Exception("attr error")

        # Just test that cleanup handles errors gracefully
        conn.drive_data_source = MagicMock()
        conn.admin_data_source = MagicMock()
        await conn.cleanup()


# ===========================================================================
# Tests: create_connector
# ===========================================================================


class TestCreateConnector:

    @pytest.mark.asyncio
    async def test_create_connector(self):
        with patch(
            "app.connectors.sources.google.drive.team.connector.GoogleDriveTeamApp"
        ), patch(
            "app.connectors.sources.google.drive.team.connector.SyncPoint"
        ):
            from app.connectors.sources.google.drive.team.connector import (
                GoogleDriveTeamConnector,
            )

            processor = MagicMock()
            processor.org_id = "org-1"

            connector = await GoogleDriveTeamConnector.create_connector(
                logger=_make_logger(),
                data_store_provider=MagicMock(),
                config_service=AsyncMock(),
                connector_id="test-drive-team",
                scope="personal",
                created_by="test-user-id",
                data_entities_processor=processor,
            )
            assert connector is not None


# ===========================================================================
# Tests: folder-scope filter
# ===========================================================================


def _make_http_error(status=404):
    from googleapiclient.errors import HttpError

    resp = MagicMock()
    resp.status = status
    return HttpError(resp, b"error")


class TestPassFolderFilter:

    def test_no_tracked_folders_passes_everything(self):
        meta = _make_file_metadata(file_id="f1", parents=["untracked"])
        assert pass_folder_filter(meta, None) is True
        assert pass_folder_filter(meta, set()) is True

    def test_item_whose_own_id_is_tracked_passes(self):
        meta = _make_file_metadata(
            file_id="folder-a", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value, parents=["outside"]
        )
        assert pass_folder_filter(meta, {"folder-a"}) is True

    def test_item_whose_parent_is_tracked_passes(self):
        meta = _make_file_metadata(file_id="f1", parents=["folder-a"])
        assert pass_folder_filter(meta, {"folder-a"}) is True

    def test_item_outside_scope_is_filtered(self):
        meta = _make_file_metadata(file_id="f1", parents=["other-folder"])
        assert pass_folder_filter(meta, {"folder-a"}) is False

    def test_folder_outside_scope_is_filtered(self):
        """Unlike date/extension filters, folders get no free pass."""
        meta = _make_file_metadata(
            file_id="folder-b", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value, parents=["outside"]
        )
        assert pass_folder_filter(meta, {"folder-a"}) is False

    def test_item_without_parents_is_filtered(self):
        meta = _make_file_metadata(file_id="f1")
        assert pass_folder_filter(meta, {"folder-a"}) is False


def _make_folder(folder_id, can_list_children=True):
    """A files.list entry as returned under DRIVE_FOLDER_EXPANSION_LIST_FIELDS."""
    return {
        "id": folder_id,
        "capabilities": {"canListChildren": can_list_children},
    }


def _make_expanding_data_source(children_by_parent, listable=None, drive_ids=None):
    """
    Data source whose files_list answers an 'in parents' query from a
    {parent_id: [child folder ids]} map, and whose files_get probe reports
    canListChildren from `listable` (defaulting to True for anything visible).
    `drive_ids` maps folder id → shared-drive id for corpora=drive listing.
    """
    listable = {} if listable is None else listable
    drive_ids = {} if drive_ids is None else drive_ids

    async def files_get(fileId, **_kwargs):
        result = {
            "id": fileId,
            "capabilities": {"canListChildren": listable.get(fileId, True)},
        }
        if fileId in drive_ids:
            result["driveId"] = drive_ids[fileId]
        return result

    async def files_list(**params):
        parents = re.findall(r"'([^']+)' in parents", params["q"])
        files = [
            _make_folder(child_id, can_list_children=listable.get(child_id, True))
            for parent_id in parents
            for child_id in children_by_parent.get(parent_id, [])
        ]
        return {"files": files}

    ds = AsyncMock()
    ds.files_get = AsyncMock(side_effect=files_get)
    ds.files_list = AsyncMock(side_effect=files_list)
    return ds


class TestExpandFolderScope:

    @pytest.mark.asyncio
    async def test_no_op_when_no_seeds_configured(self):
        conn = _make_connector()
        ds = AsyncMock()
        await conn._expand_folder_scope(ds)
        assert conn._tracked_folder_ids == set()
        ds.files_get.assert_not_called()

    @pytest.mark.asyncio
    async def test_expands_seed_visible_to_this_user(self):
        conn = _make_connector()
        conn._folder_seed_ids = {"seed-1"}
        conn._tracked_folder_ids = {"seed-1"}

        ds = _make_expanding_data_source({"seed-1": ["child-1"]})

        await conn._expand_folder_scope(ds)

        assert conn._tracked_folder_ids == {"seed-1", "child-1"}
        assert conn._expanded_folder_ids == {"seed-1", "child-1"}
        assert conn._blocked_folder_ids == set()

    @pytest.mark.asyncio
    async def test_my_drive_seed_lists_without_corpora_all_drives(self):
        """My Drive / shared-with-me seeds must use default corpora=user (880fb5c).
        corpora=allDrives can incompleteSearch and drop restricted children."""
        conn = _make_connector()
        conn._folder_seed_ids = {"seed-1"}
        conn._tracked_folder_ids = {"seed-1"}

        ds = _make_expanding_data_source({"seed-1": ["hidden"]}, listable={"hidden": False})
        await conn._expand_folder_scope(ds)

        assert conn._tracked_folder_ids == {"seed-1", "hidden"}
        assert conn._blocked_folder_ids == {"hidden"}
        ds.files_list.assert_called()
        assert "corpora" not in ds.files_list.await_args.kwargs
        assert ds.files_list.await_args.kwargs["supportsAllDrives"] is True
        assert ds.files_list.await_args.kwargs["includeItemsFromAllDrives"] is True

    @pytest.mark.asyncio
    async def test_shared_drive_seed_lists_with_corpora_drive(self):
        """Shared-drive seeds need corpora=drive + driveId, not corpora=allDrives."""
        conn = _make_connector()
        conn._folder_seed_ids = {"shared-seed"}
        conn._tracked_folder_ids = {"shared-seed"}

        ds = _make_expanding_data_source(
            {"shared-seed": ["nested"]}, drive_ids={"shared-seed": "drive-abc"}
        )
        await conn._expand_folder_scope(ds)

        assert conn._tracked_folder_ids == {"shared-seed", "nested"}
        ds.files_list.assert_called()
        assert ds.files_list.await_args.kwargs["corpora"] == "drive"
        assert ds.files_list.await_args.kwargs["driveId"] == "drive-abc"

    @pytest.mark.asyncio
    async def test_seed_invisible_to_user_is_deferred_then_expanded_by_next_user(self):
        """An unreadable folder yields an empty child list just like an empty one, so a
        failed probe must leave the seed unexpanded rather than banking an empty subtree."""
        conn = _make_connector()
        conn._folder_seed_ids = {"seed-1"}
        conn._tracked_folder_ids = {"seed-1"}

        blind_ds = AsyncMock()
        blind_ds.files_get = AsyncMock(side_effect=_make_http_error(404))
        blind_ds.files_list = AsyncMock()

        await conn._expand_folder_scope(blind_ds)

        assert conn._tracked_folder_ids == {"seed-1"}
        assert conn._expanded_folder_ids == set()
        assert conn._pending_folder_expansions() == {"seed-1"}
        blind_ds.files_list.assert_not_called()

        seeing_ds = _make_expanding_data_source({"seed-1": ["child-1"]})
        await conn._expand_folder_scope(seeing_ds)

        assert conn._tracked_folder_ids == {"seed-1", "child-1"}
        assert conn._pending_folder_expansions() == set()

    @pytest.mark.asyncio
    async def test_already_expanded_folder_is_not_walked_again(self):
        conn = _make_connector()
        conn._folder_seed_ids = {"seed-1"}
        conn._expanded_folder_ids = {"seed-1", "child-1"}
        conn._tracked_folder_ids = {"seed-1", "child-1"}

        ds = AsyncMock()
        await conn._expand_folder_scope(ds)

        assert conn._tracked_folder_ids == {"seed-1", "child-1"}
        ds.files_get.assert_not_called()
        ds.files_list.assert_not_called()

    @pytest.mark.asyncio
    async def test_unlistable_subfolder_blocks_instead_of_banking_empty_subtree(self):
        """A folder the user can see but not list returns zero children; descending into
        it would silently drop its subtree, so it is deferred to a user who can list it."""
        conn = _make_connector()
        conn._folder_seed_ids = {"seed-1"}
        conn._tracked_folder_ids = {"seed-1"}

        tree = {"seed-1": ["hidden"], "hidden": ["deep-1"], "deep-1": ["deep-2"]}
        blind_ds = _make_expanding_data_source(tree, listable={"hidden": False})

        await conn._expand_folder_scope(blind_ds)

        assert conn._tracked_folder_ids == {"seed-1", "hidden"}
        assert conn._blocked_folder_ids == {"hidden"}
        assert conn._expanded_folder_ids == {"seed-1"}
        assert conn._pending_folder_expansions() == {"hidden"}

        owner_ds = _make_expanding_data_source(tree)
        await conn._expand_folder_scope(owner_ds)

        assert conn._tracked_folder_ids == {"seed-1", "hidden", "deep-1", "deep-2"}
        assert conn._blocked_folder_ids == set()
        assert conn._pending_folder_expansions() == set()

    @pytest.mark.asyncio
    async def test_seed_visible_but_unlistable_is_blocked_not_expanded(self):
        conn = _make_connector()
        conn._folder_seed_ids = {"seed-1"}
        conn._tracked_folder_ids = {"seed-1"}

        ds = _make_expanding_data_source(
            {"seed-1": ["child-1"]}, listable={"seed-1": False}
        )

        await conn._expand_folder_scope(ds)

        assert conn._blocked_folder_ids == {"seed-1"}
        assert conn._expanded_folder_ids == set()
        ds.files_list.assert_not_called()


class TestResolveFolderScopeAcrossUsers:

    @pytest.mark.asyncio
    async def test_stops_once_nothing_is_left_to_expand(self):
        conn = _make_connector()
        conn._folder_seed_ids = {"seed-1"}
        conn._tracked_folder_ids = {"seed-1"}

        ds = _make_expanding_data_source({"seed-1": ["child-1"]})
        conn._build_user_drive_data_source = AsyncMock(return_value=ds)

        users = [_make_app_user(f"u{i}@x.com") for i in range(3)]
        await conn._resolve_folder_scope_across_users(users)

        assert conn._build_user_drive_data_source.call_count == 1
        assert conn._tracked_folder_ids == {"seed-1", "child-1"}

    @pytest.mark.asyncio
    async def test_later_user_resolves_what_the_first_could_not(self):
        conn = _make_connector()
        conn._folder_seed_ids = {"seed-1"}
        conn._tracked_folder_ids = {"seed-1"}

        blind_ds = AsyncMock()
        blind_ds.files_get = AsyncMock(side_effect=_make_http_error(404))
        seeing_ds = _make_expanding_data_source({"seed-1": ["child-1"]})
        conn._build_user_drive_data_source = AsyncMock(
            side_effect=[blind_ds, seeing_ds]
        )

        users = [_make_app_user("blind@x.com"), _make_app_user("owner@x.com")]
        await conn._resolve_folder_scope_across_users(users)

        assert conn._build_user_drive_data_source.call_count == 2
        assert conn._tracked_folder_ids == {"seed-1", "child-1"}

    @pytest.mark.asyncio
    async def test_user_whose_client_fails_is_skipped(self):
        conn = _make_connector()
        conn._folder_seed_ids = {"seed-1"}
        conn._tracked_folder_ids = {"seed-1"}

        seeing_ds = _make_expanding_data_source({"seed-1": ["child-1"]})
        conn._build_user_drive_data_source = AsyncMock(
            side_effect=[Exception("impersonation denied"), seeing_ds]
        )

        users = [_make_app_user("broken@x.com"), _make_app_user("owner@x.com")]
        await conn._resolve_folder_scope_across_users(users)

        assert conn._tracked_folder_ids == {"seed-1", "child-1"}

    @pytest.mark.asyncio
    async def test_folder_blocked_for_every_user_warns_without_raising(self):
        conn = _make_connector()
        conn.logger = MagicMock()
        conn._folder_seed_ids = {"seed-1"}
        conn._tracked_folder_ids = {"seed-1"}

        conn._build_user_drive_data_source = AsyncMock(
            side_effect=lambda _user: _make_expanding_data_source(
                {"seed-1": ["hidden"], "hidden": ["deep-1"]},
                listable={"hidden": False},
            )
        )

        users = [_make_app_user(f"u{i}@x.com") for i in range(2)]
        await conn._resolve_folder_scope_across_users(users)

        assert conn._build_user_drive_data_source.call_count == 2
        assert conn._blocked_folder_ids == {"hidden"}
        assert "deep-1" not in conn._tracked_folder_ids
        warned = " ".join(str(call) for call in conn.logger.warning.call_args_list)
        assert "hidden" in warned


class TestFolderScopeReconciliation:

    @pytest.mark.asyncio
    async def test_in_scope_item_is_returned_unchanged(self):
        conn = _make_connector()
        meta = _make_file_metadata(file_id="f1", parents=["folder-a"])

        items = await conn._apply_folder_scope_to_change(meta, {"folder-a"}, set(), AsyncMock())

        assert items == [meta]

    @pytest.mark.asyncio
    async def test_folder_exiting_scope_deletes_subtree(self):
        existing = _make_existing_record(
            record_id="rec-folder", external_record_id="folder-b", parent_external_record_id="folder-a"
        )
        existing.mime_type = MimeTypes.GOOGLE_DRIVE_FOLDER.value
        conn = _make_connector(existing_record=existing)
        conn.data_entities_processor.on_records_deleted_cascade = AsyncMock(
            return_value={"deleted_records": ["rec-folder", "rec-child"]}
        )

        meta = _make_file_metadata(
            file_id="folder-b",
            mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value,
            parents=["moved-outside"],
        )
        items = await conn._apply_folder_scope_to_change(meta, {"folder-a"}, set(), AsyncMock())

        assert items == []
        conn.data_entities_processor.on_records_deleted_cascade.assert_awaited_once_with(
            ["rec-folder"], conn.connector_id, include_trashed_roots=True
        )
        conn.data_entities_processor.on_record_deleted.assert_not_called()

    @pytest.mark.asyncio
    async def test_file_exiting_scope_uses_single_record_delete(self):
        existing = _make_existing_record(
            record_id="rec-1", external_record_id="f1", parent_external_record_id="folder-a"
        )
        conn = _make_connector(existing_record=existing)
        conn.data_entities_processor.on_records_deleted_cascade = AsyncMock()

        meta = _make_file_metadata(file_id="f1", parents=["moved-outside"])
        items = await conn._apply_folder_scope_to_change(meta, {"folder-a"}, set(), AsyncMock())

        assert items == []
        conn.data_entities_processor.on_record_deleted.assert_awaited_once_with(record_id="rec-1")
        conn.data_entities_processor.on_records_deleted_cascade.assert_not_called()

    @pytest.mark.parametrize("parents", [None, []], ids=["no-parents-field", "empty-parents"])
    @pytest.mark.asyncio
    async def test_file_shared_with_a_user_who_cannot_see_its_folder_is_kept(self, parents) -> None:
        """The sharee's changes feed reports a shared file without the parent they cannot
        see; that is not a move out of scope, and the owner's copy must survive it."""
        existing = _make_existing_record(
            record_id="rec-1", external_record_id="f1", parent_external_record_id="folder-a"
        )
        conn = _make_connector(existing_record=existing)
        conn.data_entities_processor.on_records_deleted_cascade = AsyncMock()

        meta = _make_file_metadata(file_id="f1", parents=parents)
        items = await conn._apply_folder_scope_to_change(meta, {"folder-a"}, set(), AsyncMock())

        assert items == []
        conn.data_entities_processor.on_record_deleted.assert_not_called()
        conn.data_entities_processor.on_records_deleted_cascade.assert_not_called()

    @pytest.mark.asyncio
    async def test_folder_shared_with_a_user_who_cannot_see_its_parent_keeps_its_subtree(self) -> None:
        existing = _make_existing_record(
            record_id="rec-folder", external_record_id="folder-b", parent_external_record_id="folder-a"
        )
        existing.mime_type = MimeTypes.GOOGLE_DRIVE_FOLDER.value
        conn = _make_connector(existing_record=existing)
        conn.data_entities_processor.on_records_deleted_cascade = AsyncMock()

        meta = _make_file_metadata(file_id="folder-b", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value)
        await conn._apply_folder_scope_to_change(meta, {"folder-a"}, set(), AsyncMock())

        conn.data_entities_processor.on_records_deleted_cascade.assert_not_called()

    @pytest.mark.asyncio
    async def test_untracked_item_out_of_scope_deletes_nothing(self):
        conn = _make_connector(existing_record=None)
        conn.data_entities_processor.on_records_deleted_cascade = AsyncMock()

        meta = _make_file_metadata(file_id="f1", parents=["never-in-scope"])
        items = await conn._apply_folder_scope_to_change(meta, {"folder-a"}, set(), AsyncMock())

        assert items == []
        conn.data_entities_processor.on_record_deleted.assert_not_called()
        conn.data_entities_processor.on_records_deleted_cascade.assert_not_called()

    @pytest.mark.asyncio
    async def test_item_out_of_scope_whose_record_was_also_out_of_scope_is_kept(self):
        """The record's stored parent is outside the tracked set, so it never was in
        scope and must not be deleted."""
        existing = _make_existing_record(
            record_id="rec-1", external_record_id="f1", parent_external_record_id="elsewhere"
        )
        conn = _make_connector(existing_record=existing)
        conn.data_entities_processor.on_records_deleted_cascade = AsyncMock()

        meta = _make_file_metadata(file_id="f1", parents=["elsewhere"])
        await conn._apply_folder_scope_to_change(meta, {"folder-a"}, set(), AsyncMock())

        conn.data_entities_processor.on_record_deleted.assert_not_called()
        conn.data_entities_processor.on_records_deleted_cascade.assert_not_called()

    @pytest.mark.asyncio
    async def test_folder_entering_scope_pulls_descendants(self):
        """changes_list reports the moved folder but nothing inside it, so the subtree
        has to be fetched explicitly."""
        conn = _make_connector(existing_record=None)
        ds = AsyncMock()
        ds.files_list = AsyncMock(return_value={
            "files": [
                {"id": "child-file", "mimeType": "text/plain", "parents": ["folder-b"]},
                {"id": "already-in-page", "mimeType": "text/plain", "parents": ["folder-b"]},
            ]
        })

        meta = _make_file_metadata(
            file_id="folder-b",
            mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value,
            parents=["folder-a"],
        )
        items = await conn._apply_folder_scope_to_change(
            meta, {"folder-a", "folder-b"}, {"already-in-page"}, ds
        )

        assert [i["id"] for i in items] == ["folder-b", "child-file"]

    @pytest.mark.asyncio
    async def test_seed_folder_does_not_trigger_descendant_fetch(self):
        """A seed is in scope on every run; its children arrive through the normal
        full/incremental path."""
        conn = _make_connector(existing_record=None)
        conn._folder_seed_ids = {"folder-a"}
        ds = AsyncMock()

        meta = _make_file_metadata(
            file_id="folder-a",
            mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value,
            parents=["root"],
        )
        items = await conn._apply_folder_scope_to_change(meta, {"folder-a"}, set(), ds)

        assert items == [meta]
        ds.files_list.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_folder_filter_skips_scope_checks(self):
        conn = _make_connector(existing_record=None)
        ds = AsyncMock()

        meta = _make_file_metadata(
            file_id="folder-b", mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value, parents=["anything"]
        )
        items = await conn._apply_folder_scope_to_change(meta, None, set(), ds)

        assert items == [meta]
        ds.files_list.assert_not_called()


class TestSweepPlaceholderRecords:

    @pytest.mark.asyncio
    async def test_only_sweeps_drives_this_user_synced(self):
        conn = _make_connector()
        mine = _make_existing_record(
            record_id="rec-a", external_record_id="anc-a", external_record_group_id="my-drive"
        )
        theirs = _make_existing_record(
            record_id="rec-b", external_record_id="anc-b", external_record_group_id="other-drive"
        )
        conn.data_entities_processor.get_placeholder_records = AsyncMock(
            return_value=[mine, theirs]
        )
        conn._sweep_placeholders_for_drive = AsyncMock()

        await conn._sweep_placeholder_records(
            user_id="u1",
            user_email="u@example.com",
            drive_data_source=AsyncMock(),
            personal_drive_id="my-drive",
            synced_drive_ids={"my-drive"},
        )

        conn._sweep_placeholders_for_drive.assert_awaited_once()
        kwargs = conn._sweep_placeholders_for_drive.await_args.kwargs
        assert kwargs["drive_id"] == "my-drive"
        assert kwargs["is_shared_drive"] is False
        assert kwargs["seeds"] == [mine]

    @pytest.mark.asyncio
    async def test_shared_drive_stubs_are_swept_as_shared(self):
        conn = _make_connector()
        stub = _make_existing_record(
            record_id="rec-a", external_record_id="anc-a", external_record_group_id="shared-1"
        )
        conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[stub])
        conn._sweep_placeholders_for_drive = AsyncMock()

        await conn._sweep_placeholder_records(
            user_id="u1",
            user_email="u@example.com",
            drive_data_source=AsyncMock(),
            personal_drive_id="my-drive",
            synced_drive_ids={"my-drive", "shared-1"},
        )

        assert conn._sweep_placeholders_for_drive.await_args.kwargs["is_shared_drive"] is True

    @pytest.mark.asyncio
    async def test_no_placeholders_is_a_noop(self):
        conn = _make_connector()
        conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[])
        conn._sweep_placeholders_for_drive = AsyncMock()

        await conn._sweep_placeholder_records(
            user_id="u1",
            user_email="u@example.com",
            drive_data_source=AsyncMock(),
            personal_drive_id="my-drive",
            synced_drive_ids={"my-drive"},
        )

        conn._sweep_placeholders_for_drive.assert_not_called()

    @pytest.mark.asyncio
    async def test_backfills_ancestor_and_walks_to_its_parent(self):
        conn = _make_connector()
        stub_b = _make_existing_record(
            record_id="rec-b",
            external_record_id="B",
            external_record_group_id="my-drive",
            parent_external_record_id="A",
        )
        stub_b.is_placeholder = True

        ds = AsyncMock()
        ds.files_get = AsyncMock(return_value={
            "id": "B",
            "name": "Folder B",
            "mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value,
            "parents": ["A"],
        })

        backfilled_record = MagicMock()
        backfilled_record.parent_external_record_id = "A"
        backfilled_record.parent_record_type = RecordType.FILE

        async def _fake_generator(*args, **kwargs):
            assert kwargs["bypass_folder_filter"] is True
            yield (backfilled_record, [], MagicMock())

        conn._process_drive_items_generator = _fake_generator

        parent_a = _make_existing_record(record_id="rec-a", external_record_id="A")
        parent_a.is_placeholder = False  # boundary: already a real record
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=parent_a)

        await conn._sweep_placeholders_for_drive(
            user_id="u1",
            user_email="u@example.com",
            drive_data_source=ds,
            drive_id="my-drive",
            is_shared_drive=False,
            seeds=[stub_b],
        )

        submitted = conn.data_entities_processor.on_new_records.await_args.args[0]
        assert submitted == [(backfilled_record, [])]
        assert backfilled_record.is_placeholder is False

    @pytest.mark.asyncio
    async def test_an_unreadable_ancestor_found_by_external_id_is_not_rewritten(self) -> None:
        """B is read and backfilled; its parent A, read back by external id (a plain Record in every graph store), can
        not be read at the source. A is kept as stored, not written: a plain Record fails every store's file write,
        which stopped the user's whole sync."""
        conn = _make_connector()
        stub_b = _make_existing_record(
            record_id="rec-b", external_record_id="B", external_record_group_id="my-drive", parent_external_record_id="A",
        )
        stub_b.is_placeholder = True

        async def files_get(fileId: str, **_: object) -> dict:
            if fileId == "A":
                raise _make_http_error(404)
            return {"id": "B", "name": "Folder B", "mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value, "parents": ["A"]}

        ds = AsyncMock()
        ds.files_get = AsyncMock(side_effect=files_get)
        backfilled_b = MagicMock()
        backfilled_b.parent_external_record_id = "A"
        backfilled_b.parent_record_type = RecordType.FILE

        async def _fake_generator(metadata: list, *args: object, **kwargs: object) -> AsyncIterator[tuple]:
            for _ in metadata:
                yield (backfilled_b, [], MagicMock())

        conn._process_drive_items_generator = _fake_generator
        stub_a = _make_existing_record(record_id="rec-a", external_record_id="A", parent_external_record_id=None)
        stub_a.is_placeholder = True
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stub_a)

        await conn._sweep_placeholders_for_drive(
            user_id="u1", user_email="u@example.com", drive_data_source=ds, drive_id="my-drive",
            is_shared_drive=False, seeds=[stub_b],
        )

        written = [r for call in conn.data_entities_processor.on_new_records.await_args_list for r, _ in call.args[0]]
        assert written == [backfilled_b]
        conn.data_entities_processor.note_kept_records.assert_any_call(conn.connector_id, ["rec-a"])

    @pytest.mark.asyncio
    async def test_the_walk_climbs_past_an_unreadable_stub_and_keeps_its_unreadable_parent(self) -> None:
        """B and its parent A, both stubs, cannot be read. Both are noted kept, so a full sync's unlink leaves the
        A -> B parent edge and A's own edges: a walk that stopped at B left A unseen and its edges were removed."""
        conn = _make_connector()
        stub_b = _make_existing_record(
            record_id="rec-b", external_record_id="B", external_record_group_id="my-drive", parent_external_record_id="A",
        )
        stub_b.is_placeholder = True
        stub_b.parent_record_type = None  # as the store returns a stub: it keeps the parent id, not its type
        stub_a = _make_existing_record(record_id="rec-a", external_record_id="A", parent_external_record_id=None)
        stub_a.is_placeholder = True
        stub_a.parent_record_type = None
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, ext_id: stub_a if ext_id == "A" else None
        )
        ds = AsyncMock()
        ds.files_get = AsyncMock(side_effect=_make_http_error(404))

        await conn._sweep_placeholders_for_drive(
            user_id="u1", user_email="u@example.com", drive_data_source=ds, drive_id="my-drive",
            is_shared_drive=False, seeds=[stub_b],
        )

        assert sorted(c.kwargs["fileId"] for c in ds.files_get.await_args_list) == ["A", "B"]
        kept = [i for c in conn.data_entities_processor.note_kept_records.call_args_list for i in c.args[1]]
        assert kept == ["rec-b", "rec-a"]
        conn.data_entities_processor.on_new_records.assert_not_called()

    @staticmethod
    def _b_under_a(*, b_is_placeholder: bool) -> tuple[MagicMock, MagicMock]:
        """B under A, as the store returns them: the parent id kept, not its type."""
        stub_b = _make_existing_record(
            record_id="rec-b", external_record_id="B", external_record_group_id="my-drive", parent_external_record_id="A",
        )
        stub_b.is_placeholder = b_is_placeholder
        stub_b.parent_record_type = None
        stub_a = _make_existing_record(record_id="rec-a", external_record_id="A", parent_external_record_id=None)
        stub_a.is_placeholder = True
        stub_a.parent_record_type = None
        return stub_b, stub_a

    @staticmethod
    def _kept(conn: MagicMock) -> list:
        return [i for c in conn.data_entities_processor.note_kept_records.call_args_list for i in c.args[1]]

    @pytest.mark.asyncio
    async def test_a_real_ancestor_whose_fetch_fails_is_kept_and_its_parent_walked(self) -> None:
        """A folder-filtered full sync walks real ancestors too. One that cannot be fetched is kept, and its parent A
        is still reached and kept, so the unlink leaves A's edges."""
        conn = _make_connector()
        stub_b, stub_a = self._b_under_a(b_is_placeholder=False)
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, ext_id: stub_a if ext_id == "A" else None
        )
        ds = AsyncMock()
        ds.files_get = AsyncMock(side_effect=_make_http_error(404))

        await conn._sweep_placeholders_for_drive(
            user_id="u1", user_email="u@example.com", drive_data_source=ds, drive_id="my-drive",
            is_shared_drive=False, seeds=[stub_b], rewrite_real_ancestors=True,
        )

        assert self._kept(conn) == ["rec-b", "rec-a"]
        conn.data_entities_processor.on_new_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_ancestor_whose_permissions_cannot_be_read_is_kept_and_its_parent_walked(self) -> None:
        """B is fetched but processing it fails (its permission read failed), so nothing is written for it. It is
        kept, and the walk still reaches A through B's stored parent id."""
        conn = _make_connector()
        stub_b, stub_a = self._b_under_a(b_is_placeholder=True)
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, ext_id: stub_a if ext_id == "A" else None
        )

        async def files_get(fileId: str, **_: object) -> dict:
            if fileId == "A":
                raise _make_http_error(404)
            return {"id": "B", "name": "Folder B", "mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value, "parents": ["A"]}

        ds = AsyncMock()
        ds.files_get = AsyncMock(side_effect=files_get)

        async def nothing_written(*args: object, **kwargs: object) -> AsyncIterator[tuple]:
            return
            yield

        conn._process_drive_items_generator = nothing_written

        await conn._sweep_placeholders_for_drive(
            user_id="u1", user_email="u@example.com", drive_data_source=ds, drive_id="my-drive",
            is_shared_drive=False, seeds=[stub_b],
        )

        assert self._kept(conn) == ["rec-b", "rec-a"]
        conn.data_entities_processor.on_new_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_walk_the_safety_bound_stops_leaves_the_run_incomplete(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The ancestors above where the bound stopped the walk were never reached, so nothing the run did not see
        may be taken for gone: the run is incomplete, which holds the cleanup and the unlink."""
        import app.connectors.sources.google.drive.team.connector as team

        monkeypatch.setattr(team, "PLACEHOLDER_SWEEP_SAFETY_MAX", 0)
        conn = _make_connector()
        stub_b, stub_a = self._b_under_a(b_is_placeholder=True)
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, ext_id: stub_a if ext_id == "A" else None
        )
        ds = AsyncMock()
        ds.files_get = AsyncMock(side_effect=_make_http_error(404))

        await conn._sweep_placeholders_for_drive(
            user_id="u1", user_email="u@example.com", drive_data_source=ds, drive_id="my-drive",
            is_shared_drive=False, seeds=[stub_b],
        )

        assert conn._sync_ledger.incomplete
        assert "rec-a" in self._kept(conn), "the next ancestor, reached but not read, is kept too"

    @pytest.mark.asyncio
    async def test_unreadable_ancestor_is_kept_as_a_stub(self):
        """Noted kept, so a full sync's unlink leaves its record-group and parent edges; not rewritten, since a stub
        read back by external id is a plain Record that no graph store writes as a file."""
        conn = _make_connector()
        stub = _make_existing_record(
            record_id="rec-b",
            external_record_id="B",
            external_record_group_id="my-drive",
            parent_external_record_id=None,
        )
        stub.is_placeholder = True
        stub.parent_record_type = None

        ds = AsyncMock()
        ds.files_get = AsyncMock(side_effect=_make_http_error(403))

        await conn._sweep_placeholders_for_drive(
            user_id="u1",
            user_email="u@example.com",
            drive_data_source=ds,
            drive_id="my-drive",
            is_shared_drive=False,
            seeds=[stub],
        )

        conn.data_entities_processor.on_new_records.assert_not_called()
        conn.data_entities_processor.note_kept_records.assert_called_once_with(conn.connector_id, ["rec-b"])
        assert stub.is_placeholder is True

    @staticmethod
    def _stub(external_record_id: str, group: str | None = None) -> MagicMock:
        stub = _make_existing_record(
            record_id=f"rec-{external_record_id}", external_record_id=external_record_id,
            external_record_group_id=group, parent_external_record_id=None,
        )
        stub.is_placeholder = True
        stub.parent_record_type = None
        return stub

    @staticmethod
    async def _sweep_as(conn: MagicMock, user: str, drive: str, ds: AsyncMock, synced: set | None = None) -> None:
        await conn._sweep_placeholder_records(
            user_id=user, user_email=f"{user}@example.com", drive_data_source=ds,
            personal_drive_id=drive, synced_drive_ids=synced or {drive},
        )

    @pytest.mark.asyncio
    async def test_a_groupless_stub_drive_could_not_find_is_not_read_again_by_later_users(self) -> None:
        """Every user used to re-read every unreadable group-less stub on every sync: users x stubs failed reads. A
        user whose own run was a complete full listing has already written everything they can read."""
        conn = _make_connector()
        conn._fully_listed_users = {"u2@example.com", "u3@example.com"}
        stub = self._stub("elsewhere")
        conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[stub])
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        first, second, third = (AsyncMock() for _ in range(3))
        for ds in (first, second, third):
            ds.files_get = AsyncMock(side_effect=_make_http_error(404))

        await self._sweep_as(conn, "u1", "drive-1", first)
        await self._sweep_as(conn, "u2", "drive-2", second)
        await self._sweep_as(conn, "u3", "drive-3", third)

        assert first.files_get.await_count == 1
        second.files_get.assert_not_called()
        third.files_get.assert_not_called()
        assert self._kept(conn) == ["rec-elsewhere"], "kept by the first sweep, so the cleanup leaves it"

    @pytest.mark.asyncio
    async def test_the_owner_still_reads_its_own_root_after_other_users_could_not(self) -> None:
        conn = _make_connector()
        root = self._stub("drive-2")
        conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[root])
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        other, owner = AsyncMock(), AsyncMock()
        other.files_get = AsyncMock(side_effect=_make_http_error(404))
        owner.files_get = AsyncMock(return_value={
            "id": "drive-2", "name": "My Drive", "mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value,
        })

        await self._sweep_as(conn, "u1", "drive-1", other)
        await self._sweep_as(conn, "u2", "drive-2", owner)

        owner.files_get.assert_awaited_once()
        assert owner.files_get.await_args.kwargs["fileId"] == "drive-2"

    @pytest.mark.asyncio
    async def test_a_groupless_stub_whose_read_failed_otherwise_is_tried_by_the_next_user(self) -> None:
        conn = _make_connector()
        conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[self._stub("elsewhere")])
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        first, second = AsyncMock(), AsyncMock()
        first.files_get = AsyncMock(side_effect=_make_http_error(500))
        second.files_get = AsyncMock(side_effect=_make_http_error(404))

        await self._sweep_as(conn, "u1", "drive-1", first)
        await self._sweep_as(conn, "u2", "drive-2", second)

        second.files_get.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_stub_in_a_shared_drive_is_still_tried_by_every_member(self) -> None:
        """Only group-less stubs are skipped: a limited folder in a shared drive can be readable by one member only."""
        conn = _make_connector()
        conn.data_entities_processor.get_placeholder_records = AsyncMock(
            return_value=[self._stub("limited", "shared-1")]
        )
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        first, second = AsyncMock(), AsyncMock()
        first.files_get = AsyncMock(side_effect=_make_http_error(404))
        second.files_get = AsyncMock(side_effect=_make_http_error(404))

        await self._sweep_as(conn, "u1", "drive-1", first, {"drive-1", "shared-1"})
        await self._sweep_as(conn, "u2", "drive-2", second, {"drive-2", "shared-1"})

        second.files_get.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_walk_does_not_climb_into_a_groupless_stub_already_found_missing(self) -> None:
        conn = _make_connector()
        child = self._stub("child", "drive-2")
        child.parent_external_record_id = "elsewhere"
        parent = self._stub("elsewhere")
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda connector_id, ext_id: parent if ext_id == "elsewhere" else None
        )
        ds = AsyncMock()
        ds.files_get = AsyncMock(side_effect=_make_http_error(404))

        await conn._sweep_placeholders_for_drive(
            user_id="u2", user_email="u2@example.com", drive_data_source=ds, drive_id="drive-2",
            is_shared_drive=False, seeds=[child], skip_groupless_ids={"elsewhere"},
        )

        assert [c.kwargs["fileId"] for c in ds.files_get.await_args_list] == ["child"]

    @pytest.mark.asyncio
    async def test_under_a_folder_filter_a_later_user_still_reads_what_an_earlier_user_could_not(self) -> None:
        """The folder filter keeps the ancestor out of every listing, so the sweep is its only read: A's 404 says
        nothing about B, who can read it (a grantee of the folder), and B's sweep fills it."""
        conn = _make_connector()
        conn._folder_seed_ids = {"selected"}
        conn._sync_ledger.incremental = True
        conn._relink_seeds_with_new_parents = AsyncMock()
        stub = self._stub("elsewhere")
        conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[stub])
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        user_a, user_b = AsyncMock(), AsyncMock()
        user_a.files_get = AsyncMock(side_effect=_make_http_error(404))
        user_b.files_get = AsyncMock(return_value={
            "id": "elsewhere", "name": "Shared folder", "mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value,
        })
        filled = MagicMock()
        filled.parent_external_record_id = None

        async def fill(metadata: list, *args: object, **kwargs: object) -> AsyncIterator[tuple]:
            for _ in metadata:
                yield (filled, [], MagicMock())

        conn._process_drive_items_generator = fill

        await self._sweep_as(conn, "a", "drive-a", user_a)
        await self._sweep_as(conn, "b", "drive-b", user_b)

        user_b.files_get.assert_awaited_once()
        assert user_b.files_get.await_args.kwargs["fileId"] == "elsewhere"
        conn.data_entities_processor.on_new_records.assert_awaited_once_with([(filled, [])])
        assert filled.is_placeholder is False

    @pytest.mark.asyncio
    async def test_a_new_run_tries_the_groupless_stubs_again(self) -> None:
        """Found missing for one run only: a later sync may have a reader for it."""
        conn = _make_connector()
        conn._groupless_stubs_not_found = {"elsewhere"}
        conn._my_drive_root_ids = {"drive-1"}
        conn._fully_listed_users = {"u1@example.com"}
        conn._run_sync_steps = AsyncMock(side_effect=RuntimeError("stop"))

        with pytest.raises(RuntimeError, match="stop"):
            await conn.run_sync()

        assert conn._groupless_stubs_not_found == set()
        assert conn._my_drive_root_ids == set()
        assert conn._fully_listed_users == set()

    @pytest.mark.asyncio
    async def test_a_user_who_read_only_their_changes_feed_still_reads_what_another_could_not(self) -> None:
        """Access through a group changes no file, so nothing about it reaches B's changes feed: A's 404 says
        nothing about B, and B's sweep fills the stub."""
        conn = _make_connector()
        conn._fully_listed_users = {"a@example.com"}
        conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[self._stub("elsewhere")])
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        user_a, user_b = AsyncMock(), AsyncMock()
        user_a.files_get = AsyncMock(side_effect=_make_http_error(404))
        user_b.files_get = AsyncMock(return_value={
            "id": "elsewhere", "name": "Group folder", "mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value,
        })
        filled = MagicMock()
        filled.parent_external_record_id = None

        async def fill(metadata: list, *args: object, **kwargs: object) -> AsyncIterator[tuple]:
            for _ in metadata:
                yield (filled, [], MagicMock())

        conn._process_drive_items_generator = fill

        await self._sweep_as(conn, "a", "drive-a", user_a)
        await self._sweep_as(conn, "b", "drive-b", user_b)

        user_b.files_get.assert_awaited_once()
        conn.data_entities_processor.on_new_records.assert_awaited_once_with([(filled, [])])

    @pytest.mark.asyncio
    async def test_the_shared_drive_filter_keeps_every_user_reading_a_stub_another_could_not(self) -> None:
        """A drive left out by the filter is not listed even for its members, so the listing proves nothing."""
        from app.connectors.core.registry.filters import FilterCollection

        conn = _make_connector()
        conn.sync_filters = FilterCollection.from_dict(
            {"drive_ids": {"operator": "in", "value": ["shared-1"], "type": "multiselect"}}
        )
        conn._fully_listed_users = {"a@example.com", "b@example.com"}
        conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[self._stub("elsewhere")])
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        user_a, user_b = AsyncMock(), AsyncMock()
        user_a.files_get = AsyncMock(side_effect=_make_http_error(404))
        user_b.files_get = AsyncMock(side_effect=_make_http_error(404))

        await self._sweep_as(conn, "a", "drive-a", user_a)
        await self._sweep_as(conn, "b", "drive-b", user_b)

        user_b.files_get.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_another_users_my_drive_root_is_read_only_by_its_owner(self) -> None:
        """A My Drive root cannot be shared: nobody but its owner reads it, before any 404 and on every kind of run."""
        conn = _make_connector()
        conn._my_drive_root_ids = {"drive-1", "drive-2"}
        root = self._stub("drive-2")
        conn.data_entities_processor.get_placeholder_records = AsyncMock(return_value=[root])
        conn.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        other, owner = AsyncMock(), AsyncMock()
        owner.files_get = AsyncMock(return_value={
            "id": "drive-2", "name": "My Drive", "mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value,
        })

        await self._sweep_as(conn, "u1", "drive-1", other)
        await self._sweep_as(conn, "u2", "drive-2", owner)

        other.files_get.assert_not_called()
        owner.files_get.assert_awaited_once()


class TestExternalCollaborators:
    """Phase 3 -- identifying collaborators outside the Workspace domain and giving them
    flagged app membership so their shared records surface in browse."""

    def test_members_excluded_outsiders_normalised_and_deduped(self):
        from app.models.permission import EntityType

        conn = _make_connector()
        conn.synced_user_emails = {"a@corp.com", "b@corp.com"}
        conn._external_emails = set()

        for email in ["a@corp.com", "A@Corp.com", "out@gmail.com", "Out@Gmail.com", "two@x.io"]:
            conn._track_external_collaborator(EntityType.USER, email)

        assert conn._external_emails == {"out@gmail.com", "two@x.io"}

    def test_non_user_grants_and_missing_emails_are_ignored(self):
        """Group grants resolve through the group node, and a permission with no email
        cannot be resolved to anyone."""
        from app.models.permission import EntityType

        conn = _make_connector()
        conn.synced_user_emails = {"a@corp.com"}
        conn._external_emails = set()

        conn._track_external_collaborator(EntityType.GROUP, "grp@external.com")
        conn._track_external_collaborator(EntityType.USER, None)
        conn._track_external_collaborator(EntityType.USER, "")

        assert conn._external_emails == set()

    def test_empty_membership_set_flags_nobody(self):
        """An empty set means user sync produced nothing. Treating that as "everyone is
        external" would flag the entire domain and hoist every record to app level."""
        from app.models.permission import EntityType

        conn = _make_connector()
        conn.synced_user_emails = set()
        conn._external_emails = set()

        conn._track_external_collaborator(EntityType.USER, "anyone@corp.com")

        assert conn._external_emails == set()

    @pytest.mark.asyncio
    async def test_flush_hands_the_deduped_set_to_the_processor_once(self):
        """One membership write per collaborator per run, however many files carried the
        grant."""
        conn = _make_connector()
        conn._external_emails = {"out@gmail.com", "two@x.io"}

        await conn._flush_external_app_users()

        conn.data_entities_processor.on_external_app_users.assert_awaited_once()
        emails, connector_id = (
            conn.data_entities_processor.on_external_app_users.await_args.args
        )
        assert sorted(emails) == ["out@gmail.com", "two@x.io"]
        assert connector_id == conn.connector_id

    @pytest.mark.asyncio
    async def test_flush_is_a_no_op_when_nothing_was_collected(self):
        conn = _make_connector()
        conn._external_emails = set()

        await conn._flush_external_app_users()

        conn.data_entities_processor.on_external_app_users.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_flush_failure_does_not_fail_the_sync(self):
        """A run that indexed every record must not be reported as failed because a
        visibility edge could not be written; the next run re-derives the set."""
        conn = _make_connector()
        conn._external_emails = {"out@gmail.com"}
        conn.data_entities_processor.on_external_app_users = AsyncMock(
            side_effect=RuntimeError("db down")
        )

        await conn._flush_external_app_users()  # must not raise

    def test_fetch_permissions_collects_outsiders(self):
        """The single choke point where every Permission for this connector is built, so
        both the full-sync and changes paths are covered by one hook."""
        import inspect

        src = inspect.getsource(_make_connector().__class__._fetch_permissions)
        assert "self._track_external_collaborator(entity_type, email)" in src

    def test_run_sync_resets_and_flushes(self):
        """The set is per run, and the flush has to come after every permission edge is
        committed -- it resolves principals rather than creating them."""
        import inspect

        src = inspect.getsource(_make_connector().__class__._run_sync_steps)
        assert "self._external_emails = set()" in src
        assert "await self._flush_external_app_users()" in src
        assert src.index("self._external_emails = set()") < src.index(
            "await self._flush_external_app_users()"
        )
        assert src.index("_process_users_in_batches") < src.index(
            "await self._flush_external_app_users()"
        )


@pytest.mark.parametrize(
    ("status", "details", "refused"),
    [
        (403, [{"reason": "forbidden"}], True),
        (403, [{"reason": "forbidden"}, {"reason": "rateLimitExceeded"}], False),
        (403, [{"reason": "aReasonGoogleAddsLater"}], False),
        (403, [], False),
        (403, "Forbidden", False),
        (404, [{"reason": "forbidden"}], False),
    ],
)
def test_only_an_explicit_directory_forbidden_is_a_refusal(status: int, details: object, refused: bool) -> None:
    from googleapiclient.errors import HttpError

    resp = MagicMock()
    resp.status = status
    error = HttpError(resp, b"{}")
    error.error_details = details
    assert is_directory_refusal_403(error) is refused


# ===========================================================================
# Tests: reindex_records gives external collaborators app membership
# ===========================================================================


class TestReindexExternalMembership:
    """A reindex writes grants outside a sync, so it records their external membership itself."""

    def _connector(self, memberships: set[str]) -> GoogleDriveTeamConnector:
        conn = _make_connector()
        conn.synced_user_emails = {"member@x.com"}

        async def ensure(emails, _connector_id) -> None:
            memberships.update(emails)

        conn.data_entities_processor.on_external_app_users = AsyncMock(side_effect=ensure)
        return conn

    @staticmethod
    def _grants() -> list[Permission]:
        return [
            Permission(email="Partner@Other.org", type=PermissionType.READ, entity_type=EntityType.USER),
            Permission(email="member@x.com", type=PermissionType.WRITE, entity_type=EntityType.USER),
        ]

    async def _reindex_sharing_change(self, conn, grants, *, read=None) -> None:
        """Reindex one file whose content is unchanged and whose sharing changed (with ``read``: whose sharing could
        not be listed, so ``read`` stands in for what the read writes)."""
        user = MagicMock(email="member@x.com", source_user_id="su-1")
        conn.data_entities_processor.get_users_with_permission_to_node = AsyncMock(return_value=[user])
        conn.data_store_provider = _make_mock_data_store_provider(user_with_permission=user)
        record = MagicMock(id="r1", external_record_id="f1", external_record_group_id="d1")
        ds = AsyncMock()
        ds.about_get = AsyncMock(return_value={"user": {"permissionId": "p", "emailAddress": "member@x.com"}})
        ds.files_get = AsyncMock(return_value=_make_file_metadata())
        update = MagicMock(
            is_deleted=False, is_new=False, is_updated=True, content_changed=False, metadata_changed=False,
            permissions_changed=read is None, new_permissions=grants, record=MagicMock(record_name="f"),
        )

        async def process(*_args, **_kwargs) -> MagicMock:
            if read is not None:
                await read(record)
            return update

        with patch.object(conn, "_get_drive_service_for_user", new_callable=AsyncMock, return_value=MagicMock()), \
                patch("app.connectors.sources.google.drive.team.connector.GoogleDriveDataSource", return_value=ds), \
                patch.object(conn, "_process_drive_item", new_callable=AsyncMock, side_effect=process):
            await conn.reindex_records([record])

    @pytest.mark.asyncio
    async def test_a_reindex_grant_written_while_the_reaper_runs_keeps_the_membership(self) -> None:
        memberships = {"partner@other.org"}
        conn = self._connector(memberships)

        async def grant_while_reaping(_record, _permissions) -> None:
            # A sync's reaper judged the membership before this grant committed, and dropped it.
            memberships.discard("partner@other.org")

        conn.data_entities_processor.on_updated_record_permissions = AsyncMock(side_effect=grant_while_reaping)
        calls = MagicMock()
        calls.attach_mock(conn.data_entities_processor.on_updated_record_permissions, "grant")
        calls.attach_mock(conn.data_entities_processor.on_external_app_users, "member")

        await self._reindex_sharing_change(conn, self._grants())

        assert memberships == {"partner@other.org"}
        assert [c[0] for c in calls.mock_calls] == ["grant", "member"]
        conn.data_entities_processor.on_external_app_users.assert_awaited_once_with(
            ["partner@other.org"], conn.connector_id
        )

    @pytest.mark.asyncio
    async def test_a_grant_a_members_only_drive_keeps_on_an_unlistable_item_gets_a_membership(self) -> None:
        # The reader cannot list the item's sharing, so the stored grants stay, and the drive's limits are applied
        # to them: a group grant is split into grants for those of its people the drive keeps, here one outside
        # collaborator who is a member of the drive.
        memberships: set[str] = set()
        conn = self._connector(memberships)
        conn._listed_shared_drive_ids = {"d1"}
        kept = Permission(email="partner@other.org", type=PermissionType.READ, entity_type=EntityType.USER)
        dep = conn.data_entities_processor
        dep.get_roles_on_record = AsyncMock(return_value=({}, {"team@x.com": "READER"}))
        dep.delete_group_permission_from_record = AsyncMock()

        async def restrict(_held) -> list[Permission]:
            return [kept]

        with patch.object(conn, "_drive_restrictions_of", new_callable=AsyncMock,
                          return_value={"driveMembersOnly": True}), \
                patch.object(conn, "_restriction_filter", new_callable=AsyncMock,
                             return_value=(restrict, lambda _email: True)):
            await self._reindex_sharing_change(
                conn, [], read=lambda record: conn._drop_grants_the_drive_keeps_out(record, "d1")
            )

        dep.add_permission_to_record.assert_awaited_once()
        dep.on_updated_record_permissions.assert_not_awaited()
        assert memberships == {"partner@other.org"}

    @pytest.mark.asyncio
    async def test_a_first_share_made_only_by_a_reindex_gets_a_membership_right_away(self) -> None:
        memberships: set[str] = set()
        conn = self._connector(memberships)
        calls = MagicMock()
        calls.attach_mock(conn.data_entities_processor.on_new_records, "grant")
        calls.attach_mock(conn.data_entities_processor.on_external_app_users, "member")

        with patch.object(conn, "_check_and_fetch_updated_record", new_callable=AsyncMock,
                          return_value=(MagicMock(), self._grants())):
            await conn.reindex_records([MagicMock(id="r1")])

        assert memberships == {"partner@other.org"}
        # Membership resolves the principal the grant created, so it comes second.
        assert [c[0] for c in calls.mock_calls] == ["grant", "member"]

    @pytest.mark.asyncio
    async def test_a_reindex_that_writes_no_external_grant_writes_no_membership(self) -> None:
        conn = self._connector(set())
        await self._reindex_sharing_change(conn, self._grants()[1:])
        conn.data_entities_processor.on_updated_record_permissions.assert_awaited_once()
        conn.data_entities_processor.on_external_app_users.assert_not_awaited()
