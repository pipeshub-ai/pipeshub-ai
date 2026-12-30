"""Tests for GoogleDriveTeamConnector (app/connectors/sources/google/drive/team/connector.py)."""

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from app.config.constants.arangodb import (
    Connectors,
    DeleteSource,
    MimeTypes,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.google.drive.team.connector import MAX_FAILED_ITEMS
from app.connectors.sources.google.drive.team.drive_access import DrivePermissionBatch
from app.ee.permission_sync.google_drive_workspace import (
    ALL_MEMBERS_GROUP_ID,
    _NoFolder,
    _RemovalUndecided,
)
from app.models.entities import (
    AppUser,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from tests.unit.connectors.sources.microsoft.source_accounts_stub import (
    stub_source_accounts,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_logger():
    log = logging.getLogger("test_drive_team")
    log.setLevel(logging.DEBUG)
    return log


def _make_mock_tx_store(existing_record=None):
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=existing_record)
    tx.create_record_relation = AsyncMock()
    return tx


def _make_mock_data_store_provider(existing_record=None):
    tx = _make_mock_tx_store(existing_record)
    provider = MagicMock()

    @asynccontextmanager
    async def _transaction():
        yield tx

    provider.transaction = _transaction
    provider._tx_store = tx
    return provider


def _make_google_user(email="user@example.com", user_id="guser-1", full_name="Test User"):
    return {
        "id": user_id,
        "primaryEmail": email,
        "name": {"fullName": full_name, "givenName": "Test", "familyName": "User"},
        "suspended": False,
        "creationTime": "2024-01-01T00:00:00.000Z",
        "organizations": [{"title": "Engineer"}],
    }


def _make_google_group(email="group@example.com", group_id=None, name="Engineering"):
    return {
        "id": group_id or f"grp-{email}",
        "email": email,
        "name": name,
        "description": "Test group",
        "creationTime": "2024-01-01T00:00:00.000Z",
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
        "webViewLink": f"https://drive.google.com/file/d/{file_id}/view",
    }
    if parents is not None:
        meta["parents"] = parents
    if owners is not None:
        meta["owners"] = owners
    return meta


def _make_shared_drive(drive_id="shared-drive-1", name="Shared Drive"):
    return {
        "id": drive_id,
        "name": name,
        "createdTime": "2024-06-01T00:00:00.000Z",
    }


@pytest.fixture
def connector():
    """Create a GoogleDriveTeamConnector with fully mocked dependencies."""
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
        dep.org_id = "org-123"
        dep.on_new_records = AsyncMock()
        dep.on_new_app_users = AsyncMock()
        dep.on_new_record_groups = AsyncMock()
        dep.skips_permission_writes = AsyncMock(return_value=False)
        dep.on_new_user_groups = AsyncMock()
        dep.on_record_deleted = AsyncMock()
        dep.on_record_metadata_update = AsyncMock()
        dep.on_record_content_update = AsyncMock()
        dep.on_updated_record_permissions = AsyncMock()
        dep.add_permission_to_record = AsyncMock()
        dep.get_record_by_external_id = AsyncMock(return_value=None)

        ds_provider = _make_mock_data_store_provider()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={
            "auth": {"adminEmail": "admin@example.com"},
            "credentials": {},
        })

        conn = GoogleDriveTeamConnector(
            logger=logger,
            data_entities_processor=dep,
            data_store_provider=ds_provider,
            config_service=config_service,
            connector_id="drive-team-1",
            scope="personal",
            created_by="test-user-id",
        )
        stub_source_accounts(conn)
        conn.sync_filters = FilterCollection()
        conn.indexing_filters = FilterCollection()
        conn.admin_client = MagicMock()
        conn.drive_client = MagicMock()
        conn.admin_data_source = AsyncMock()
        conn.drive_data_source = AsyncMock()
        conn.config = {"credentials": {}}
        conn._shared_drives_listed = True  # as after a run's listing; tests set the drives listed
        yield conn


# ---------------------------------------------------------------------------
# _sync_users
# ---------------------------------------------------------------------------

def _drive_403(reason: str) -> HttpError:
    return HttpError(MagicMock(status=403), json.dumps({"error": {"errors": [{"reason": reason}], "code": 403}}).encode())


class TestSyncUsers:
    """Tests for enterprise user sync."""

    async def test_syncs_users_from_admin_api(self, connector):
        connector.admin_data_source.users_list = AsyncMock(return_value={
            "users": [
                _make_google_user("alice@example.com", "u1", "Alice"),
                _make_google_user("bob@example.com", "u2", "Bob"),
            ],
        })

        await connector._sync_users()

        connector.data_entities_processor.on_new_app_users.assert_called_once()
        users = connector.data_entities_processor.on_new_app_users.call_args[0][0]
        assert len(users) == 2
        assert users[0].email == "alice@example.com"
        assert users[1].email == "bob@example.com"
        assert len(connector.synced_users) == 2

    async def test_sync_users_handles_pagination(self, connector):
        connector.admin_data_source.users_list = AsyncMock(side_effect=[
            {
                "users": [_make_google_user("alice@example.com", "u1", "Alice")],
                "nextPageToken": "page2",
            },
            {
                "users": [_make_google_user("bob@example.com", "u2", "Bob")],
            },
        ])

        await connector._sync_users()

        assert connector.admin_data_source.users_list.call_count == 2
        assert len(connector.synced_users) == 2

    async def test_sync_users_skips_user_without_email(self, connector):
        user_no_email = _make_google_user()
        user_no_email["primaryEmail"] = None
        user_no_email["email"] = ""

        connector.admin_data_source.users_list = AsyncMock(return_value={
            "users": [user_no_email],
        })

        await connector._sync_users()
        assert len(connector.synced_users) == 0

    async def test_sync_users_handles_empty_response(self, connector):
        connector.admin_data_source.users_list = AsyncMock(return_value={"users": []})

        await connector._sync_users()
        assert len(connector.synced_users) == 0

    async def test_sync_users_raises_when_no_admin_source(self, connector):
        connector.admin_data_source = None
        with pytest.raises(ValueError, match="Admin data source not initialized"):
            await connector._sync_users()

    async def test_user_active_status_mapped(self, connector):
        suspended_user = _make_google_user()
        suspended_user["suspended"] = True

        connector.admin_data_source.users_list = AsyncMock(return_value={
            "users": [suspended_user],
        })

        await connector._sync_users()
        users = connector.data_entities_processor.on_new_app_users.call_args[0][0]
        assert users[0].is_active is False


# ---------------------------------------------------------------------------
# _sync_user_groups
# ---------------------------------------------------------------------------

class TestSyncUserGroups:
    """Tests for enterprise group sync."""

    async def test_syncs_groups_and_members(self, connector):
        connector.admin_data_source.groups_list = AsyncMock(return_value={
            "groups": [_make_google_group("eng@example.com")],
        })
        connector.admin_data_source.members_list = AsyncMock(return_value={
            "members": [
                {"type": "USER", "id": "u1", "email": "alice@example.com"},
            ],
        })

        await connector._sync_user_groups()

        connector.data_entities_processor.on_new_user_groups.assert_called_once()

    async def test_skips_non_user_members(self, connector):
        connector.admin_data_source.groups_list = AsyncMock(return_value={
            "groups": [_make_google_group("eng@example.com")],
        })
        connector.admin_data_source.members_list = AsyncMock(return_value={
            "members": [
                {"type": "GROUP", "id": "g1", "email": "subgroup@example.com"},
                {"type": "CUSTOMER", "id": "c1", "email": "customer@example.com"},
            ],
        })

        await connector._sync_user_groups()
        # Stored all the same, with no direct user members.
        connector.data_entities_processor.on_new_user_groups.assert_awaited_once()
        [(_, members)] = connector.data_entities_processor.on_new_user_groups.call_args[0][0]
        assert members == []


# ---------------------------------------------------------------------------
# Permission mapping
# ---------------------------------------------------------------------------

class TestPermissionMapping:
    """Tests for Drive role → PermissionType mapping."""

    def test_owner_role(self, connector):
        assert connector._map_drive_role_to_permission_type("owner") == PermissionType.OWNER

    def test_organizer_role(self, connector):
        assert connector._map_drive_role_to_permission_type("organizer") == PermissionType.OWNER

    def test_writer_role(self, connector):
        assert connector._map_drive_role_to_permission_type("writer") == PermissionType.WRITE

    def test_fileorganizer_role(self, connector):
        assert connector._map_drive_role_to_permission_type("fileOrganizer") == PermissionType.WRITE

    def test_commenter_role(self, connector):
        assert connector._map_drive_role_to_permission_type("commenter") == PermissionType.READ

    def test_reader_role(self, connector):
        assert connector._map_drive_role_to_permission_type("reader") == PermissionType.READ

    def test_unknown_role_defaults_to_read(self, connector):
        assert connector._map_drive_role_to_permission_type("unknown") == PermissionType.READ


class TestEntityTypeMapping:
    """Tests for Drive permission type → EntityType mapping."""

    def test_user_type(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("user") == EntityType.USER

    def test_group_type(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("group") == EntityType.GROUP

    def test_domain_type(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("domain") is None

    def test_unknown_type_defaults_to_user(self, connector):
        assert connector._map_drive_permission_type_to_entity_type("unknown") == EntityType.USER


# ---------------------------------------------------------------------------
# _fetch_permissions
# ---------------------------------------------------------------------------

class TestFetchPermissions:
    """Tests for _fetch_permissions."""

    async def test_fetches_file_permissions(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "perm1", "role": "owner", "type": "user", "emailAddress": "owner@example.com"},
                {"id": "perm2", "role": "reader", "type": "user", "emailAddress": "reader@example.com"},
            ],
        })

        perms, is_fallback, _ = await connector._fetch_permissions("file-1", is_drive=False)
        assert len(perms) == 2
        assert perms[0].type == PermissionType.OWNER
        assert perms[1].type == PermissionType.READ
        assert is_fallback is False

    async def test_skips_deleted_permissions(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "perm1", "role": "owner", "type": "user", "emailAddress": "owner@example.com", "deleted": True},
            ],
        })

        perms, _, _ = await connector._fetch_permissions("file-1", is_drive=False)
        assert len(perms) == 0

    async def test_403_creates_fallback_permission_for_file(self, connector):
        from googleapiclient.errors import HttpError

        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = [{"reason": "insufficientFilePermissions"}]

        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        perms, is_fallback, _ = await connector._fetch_permissions(
            "file-1", is_drive=False, user_email="user@example.com"
        )
        assert is_fallback is True
        assert len(perms) == 1
        assert perms[0].email == "user@example.com"
        assert perms[0].type == PermissionType.READ

    async def test_empty_list_on_shared_drive_item_still_grants_the_viewer(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})

        perms, is_fallback, _ = await connector._fetch_permissions(
            "file-1", is_drive=False, user_email="viewer@example.com"
        )
        assert is_fallback is True
        assert [p.email for p in perms] == ["viewer@example.com"]

    async def test_empty_list_on_limited_folder_adds_no_grant_and_does_not_fail(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})

        perms, is_fallback, shared = await connector._fetch_permissions(
            "folder-1", is_drive=False, user_email="viewer@example.com",
            inherited_permissions_disabled=True,
        )
        assert (perms, is_fallback, shared) == ([], True, [])

    async def test_403_on_limited_folder_adds_no_grant_and_does_not_fail(self, connector) -> None:
        from googleapiclient.errors import HttpError

        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = [{"reason": "insufficientFilePermissions"}]
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        perms, is_fallback, _ = await connector._fetch_permissions(
            "folder-1", is_drive=False, user_email="viewer@example.com",
            inherited_permissions_disabled=True,
        )
        assert (perms, is_fallback) == ([], True)

    async def test_quota_403_on_limited_folder_still_raises(self, connector) -> None:
        from googleapiclient.errors import HttpError

        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"rate")
        http_error.error_details = [{"reason": "userRateLimitExceeded"}]
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        with pytest.raises(HttpError):
            await connector._fetch_permissions(
                "folder-1", is_drive=False, user_email="viewer@example.com",
                inherited_permissions_disabled=True,
            )

    async def test_empty_list_for_a_user_who_can_share_the_item_is_an_unreadable_answer(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})

        with pytest.raises(RuntimeError, match="can share"):
            await connector._fetch_permissions(
                "file-1", is_drive=False, user_email="editor@example.com", can_share=True,
            )

    async def test_list_whose_entries_are_all_left_out_by_the_connector_still_gives_the_sharer_a_fallback(self, connector) -> None:
        # a suspended owner is dropped by the connector: the source did answer with an entry
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "p1", "role": "owner", "type": "user", "emailAddress": "gone@example.com", "deleted": True},
        ]})

        perms, is_fallback, _ = await connector._fetch_permissions(
            "file-1", is_drive=False, user_email="editor@example.com", can_share=True,
        )
        assert is_fallback is True
        assert [p.email for p in perms] == ["editor@example.com"]

    async def test_reindex_of_an_item_whose_permissions_could_not_be_read_is_not_queued_as_unchanged(self, connector) -> None:
        from app.connectors.sources.google.drive.team.connector import FullSyncLedger

        record = MagicMock(external_record_id="file-1", external_record_group_id="sd-1", id="rec-1")
        service = connector.drive_data_source.client
        metadata = _make_file_metadata(file_id="file-1", name="a.txt", parents=["sd-1"])
        metadata["capabilities"] = {"canShare": True}
        metadata["driveId"] = "sd-1"
        connector._get_drive_service_with_fallback = AsyncMock(
            return_value=(service, "editor@example.com", ("pid", "editor@example.com", metadata))
        )
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        real_process = connector._process_drive_item

        async def process_with_a_ledger_swapped_meanwhile(*args: object, **kwargs: object) -> object:
            # a sync starting meanwhile replaces the ledger: no count taken before the call can be compared after it
            connector._sync_ledger = FullSyncLedger()
            return await real_process(*args, **kwargs)

        connector._process_drive_item = process_with_a_ledger_swapped_meanwhile
        with patch("app.connectors.sources.google.drive.team.connector.get_impersonation_candidates",
                   AsyncMock(return_value=["editor@example.com"])):
            with pytest.raises(Exception, match="file-1"):
                await connector._check_and_fetch_updated_record("org-1", record)

            connector.data_entities_processor.reindex_existing_records = AsyncMock()
            connector.data_entities_processor.on_new_records = AsyncMock()
            connector.data_store_provider.compare_and_set_indexing_status = AsyncMock(return_value=["rec-1"])
            await connector.reindex_records([record])
        connector.data_entities_processor.reindex_existing_records.assert_not_awaited()
        # the record the caller marked NOT_STARTED is left FAILED, which a retry of failed records selects
        connector.data_store_provider.compare_and_set_indexing_status.assert_awaited_once_with(
            ["rec-1"], "NOT_STARTED", "FAILED"
        )

    async def test_item_read_failure_is_raised_only_when_asked(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(file_id="file-1", name="a.txt", parents=["sd-1"])
        metadata["capabilities"] = {"canShare": True}
        kwargs = {"user_id": "u1", "user_email": "editor@example.com", "drive_id": "sd-1", "is_shared_drive": True}

        assert await connector._process_drive_item(metadata=metadata, **kwargs) is None
        with pytest.raises(Exception, match="file-1"):
            await connector._process_drive_item(metadata=metadata, raise_on_failure=True, **kwargs)

    async def test_item_whose_list_is_empty_for_a_user_who_can_share_it_is_failed_not_written(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(file_id="file-1", name="a.txt", parents=["sd-1"])
        metadata["capabilities"] = {"canShare": True}

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="editor@example.com",
            drive_id="sd-1", is_shared_drive=True,
        )

        assert result is None
        assert connector._sync_ledger.item_failures == 1

    async def test_item_whose_list_is_empty_for_a_user_who_cannot_share_it_still_gives_them_read(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(file_id="file-1", name="a.txt", parents=["sd-1"])
        metadata["capabilities"] = {"canShare": False}

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com",
            drive_id="sd-1", is_shared_drive=True,
        )

        assert result is not None
        assert [p.email for p in result.new_permissions] == ["viewer@example.com"]
        assert connector._sync_ledger.item_failures == 0

    @pytest.mark.parametrize("answer", [{"id": "sd-1"}, {"id": "sd-1", "restrictions": "x"}])
    @pytest.mark.parametrize("stored", [
        {},
        {"hidden_groups": [], "group_hashes": []},
        {"driveMembersOnly": False, "domainUsersOnly": False},  # looser flags than a drive tightened since
        {"driveMembersOnly": False, "domainUsersOnly": True},
    ])
    async def test_a_drive_answer_without_a_restrictions_object_is_read_as_restricted_whatever_is_stored(
        self, connector, answer, stored
    ) -> None:
        # Unknown is not unrestricted, and stored flags may be stale: both flags only narrow access, and this run
        # reads the drive again under them so they reach every item. The stored flags stay; the mark is saved last.
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=stored)
        connector.drive_delta_sync_point.delete_sync_point = AsyncMock()
        connector.drive_delta_sync_point.update_sync_point = AsyncMock()
        connector.drive_data_source.drives_get = AsyncMock(return_value=answer)
        connector._drive_restrictions = {}
        connector.synced_users = [MagicMock(source_user_id="u1")]

        await connector._reconcile_drive_restrictions({"id": "sd-1"})

        assert await connector._drive_restrictions_of("sd-1") == {"driveMembersOnly": True, "domainUsersOnly": True}
        assert connector._sync_ledger.has_gaps
        deleted = [c.args[0].split("/", 1)[1] for c in connector.drive_delta_sync_point.delete_sync_point.await_args_list]
        assert deleted == ["drives/u1_sd-1"]
        writes = [(c.args[0].split("/", 1)[-1], c.args[1]) for c in connector.drive_delta_sync_point.update_sync_point.await_args_list]
        assert writes == [("users/u1", {"reseed_shared_with_me": True, "failed_items": []}), ("shared_drive_restrictions_sd-1", {"assumed": True})]

    async def test_a_drive_still_answering_without_restrictions_is_not_read_again(self, connector) -> None:
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(
            return_value={"driveMembersOnly": False, "domainUsersOnly": False, "assumed": True}
        )
        connector.drive_delta_sync_point.delete_sync_point = AsyncMock()
        connector.drive_delta_sync_point.update_sync_point = AsyncMock()
        connector.drive_data_source.drives_get = AsyncMock(return_value={"id": "sd-1"})
        connector._drive_restrictions = {}
        connector.synced_users = [MagicMock(source_user_id="u1")]

        await connector._reconcile_drive_restrictions({"id": "sd-1"})

        assert await connector._drive_restrictions_of("sd-1") == {"driveMembersOnly": True, "domainUsersOnly": True}
        connector.drive_delta_sync_point.delete_sync_point.assert_not_awaited()
        connector.drive_delta_sync_point.update_sync_point.assert_not_awaited()

    @pytest.mark.parametrize("stored", [{"assumed": True}, {"driveMembersOnly": True, "domainUsersOnly": False, "assumed": True}])
    async def test_the_first_answer_with_restrictions_after_an_assumed_run_lists_the_drive_in_full(self, connector, stored) -> None:
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=stored)
        connector.drive_delta_sync_point.delete_sync_point = AsyncMock()
        connector.drive_delta_sync_point.update_sync_point = AsyncMock()
        connector._drive_restrictions = {}
        connector.synced_users = [MagicMock(source_user_id="u1")]

        await connector._reconcile_drive_restrictions({"id": "sd-1", "restrictions": {}})

        # The drive is read from the start; the user's own files shared with them are read again, token kept.
        deleted = [c.args[0] for c in connector.drive_delta_sync_point.delete_sync_point.await_args_list]
        assert [k.split("/", 1)[1] for k in deleted] == ["drives/u1_sd-1"]
        writes = {c.args[0].split("/", 1)[-1]: c.args[1] for c in connector.drive_delta_sync_point.update_sync_point.await_args_list}
        assert writes == {
            "users/u1": {"reseed_shared_with_me": True, "failed_items": []},
            "shared_drive_restrictions_sd-1": {
                "driveMembersOnly": False, "domainUsersOnly": False, "hidden_groups": [], "group_hashes": [], "assumed": False,
            },
        }

    def test_a_shared_read_keeps_its_mark_and_the_failed_ids_until_none_remain(self, connector, caplog) -> None:
        assert connector._reseed_fields(set(), asked=False) == {}
        assert connector._reseed_fields(set(), asked=True) == {"reseed_shared_with_me": False, "failed_items": []}
        assert connector._reseed_fields({"f2", "f1"}, asked=False) == {"reseed_shared_with_me": True, "failed_items": ["f1", "f2"]}
        # Past the cap the ids are not kept: the whole listing is read again. The log names a count only.
        many = {f"secret-{i}" for i in range(501)}
        assert connector._reseed_fields(many, asked=True) == {"reseed_shared_with_me": True, "failed_items": []}
        assert "secret-" not in caplog.text and "501" in caplog.text

    async def test_too_many_failed_items_drop_the_checkpoint_so_the_listing_is_read_again(self, connector) -> None:
        connector.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.drive_delta_sync_point.delete_sync_point = AsyncMock()

        assert await connector._keep_failed_items("k", {"f1"}) is True
        connector.drive_delta_sync_point.delete_sync_point.assert_not_awaited()
        assert await connector._keep_failed_items("k", {f"f{i}" for i in range(501)}) is False
        connector.drive_delta_sync_point.delete_sync_point.assert_awaited_once_with("k")

    async def test_files_that_wait_in_the_trash_leave_failed_ones_their_room(self, connector) -> None:
        failed = connector._track_failed_items()
        for i in range(MAX_FAILED_ITEMS):
            connector._wait_in_trash(f"w{i}", "the members of a group", in_drive=True)
        assert len(failed) == MAX_FAILED_ITEMS // 2 and connector._sync_ledger.item_failures == 0
        failed.update(f"f{i}" for i in range(MAX_FAILED_ITEMS // 2))
        assert len(failed) == MAX_FAILED_ITEMS and not connector._too_many_failed(failed)

    async def test_failed_reads_do_not_take_the_room_of_files_that_wait_in_the_trash(self, connector) -> None:
        failed = connector._track_failed_items()
        failed.update(f"f{i}" for i in range(MAX_FAILED_ITEMS))
        connector._wait_in_trash("w", "the members of a group", in_drive=True)
        assert "w" in failed and await connector._keep_failed_items("k", failed) is True

    async def test_a_file_that_waited_already_keeps_its_place(self, connector) -> None:
        failed = connector._track_failed_items()
        connector._read_again = {"earlier"}
        for i in range(MAX_FAILED_ITEMS // 2):
            connector._wait_in_trash(f"w{i}", "the members of a group", in_drive=True)
        for file_id in ("late", "earlier"):
            connector._wait_in_trash(file_id, "the members of a group", in_drive=True)
        assert "earlier" in failed and "late" not in failed

    async def test_with_every_group_read_nothing_is_asked_for_a_returning_file(self, connector) -> None:
        connector._stale_groups, connector.data_entities_processor = set(), object()  # any read would raise
        assert await connector._stale_group_over(MagicMock(), [MagicMock()]) is False

    async def test_empty_list_for_a_member_of_a_limited_folder_gives_their_own_fallback(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})

        perms, is_fallback, _ = await connector._fetch_permissions(
            "folder-1", is_drive=False, user_email="member@example.com",
            inherited_permissions_disabled=True, can_list_children=True,
        )
        assert is_fallback is True
        assert [(p.email, p.type) for p in perms] == [("member@example.com", PermissionType.READ)]

    async def test_403_for_a_member_of_a_limited_folder_gives_their_own_fallback(self, connector) -> None:
        from googleapiclient.errors import HttpError

        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = [{"reason": "insufficientFilePermissions"}]
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=http_error)

        perms, is_fallback, _ = await connector._fetch_permissions(
            "folder-1", is_drive=False, user_email="member@example.com",
            inherited_permissions_disabled=True, can_list_children=True,
        )
        assert is_fallback is True
        assert [(p.email, p.type) for p in perms] == [("member@example.com", PermissionType.READ)]

    async def test_item_for_a_member_of_a_limited_folder_is_not_failed_and_is_a_fallback(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(
            file_id="folder-1", name="Folder", mime_type="application/vnd.google-apps.folder",
            parents=["sd-1"], file_extension=None,
        )
        metadata["inheritedPermissionsDisabled"] = True
        metadata["capabilities"] = {"canListChildren": True}

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="member@example.com",
            drive_id="sd-1", is_shared_drive=True,
        )

        assert result is not None
        assert result.permissions_changed is False  # a fallback is never written as the item's list
        assert [p.email for p in result.new_permissions] == ["member@example.com"]

    async def test_user_on_limited_folder_writes_the_real_grants(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [{"id": "p1", "role": "reader", "type": "user", "emailAddress": "member@example.com"}],
        })

        perms, is_fallback, _ = await connector._fetch_permissions(
            "folder-1", is_drive=False, user_email="member@example.com",
            inherited_permissions_disabled=True,
        )
        assert is_fallback is False
        assert [p.email for p in perms] == ["member@example.com"]

    async def test_item_on_limited_folder_for_a_user_not_on_it_keeps_stored_grants(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(
            file_id="folder-1", name="Folder", mime_type="application/vnd.google-apps.folder",
            parents=["sd-1"], file_extension=None,
        )
        metadata["inheritedPermissionsDisabled"] = True

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com",
            drive_id="sd-1", is_shared_drive=True,
        )

        assert result is not None
        assert result.new_permissions == []
        assert result.permissions_changed is False
        connector.data_entities_processor.add_permission_to_record.assert_not_called()

# ---------------------------------------------------------------------------
# _sync_record_groups
# ---------------------------------------------------------------------------

class TestSyncRecordGroups:
    """Tests for syncing shared drives and personal drives."""

    async def test_syncs_shared_drives(self, connector):
        connector.drive_data_source.drives_list = AsyncMock(return_value={
            "drives": [_make_shared_drive("sd-1", "Shared 1")],
        })
        connector.drive_data_source.drives_get = AsyncMock(return_value={"id": "sd-1", "restrictions": {}})
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "organizer", "type": "user", "emailAddress": "admin@example.com"},
            ],
        })
        connector.synced_users = []  # No personal drives

        await connector._sync_record_groups()

        # Should create record group for the shared drive
        connector.data_entities_processor.on_new_record_groups.assert_called()

    async def test_raises_when_drive_source_not_initialized(self, connector):
        connector.drive_data_source = None
        with pytest.raises(ValueError, match="Drive data source not initialized"):
            await connector._sync_record_groups()


# ---------------------------------------------------------------------------
# _process_drive_item (team)
# ---------------------------------------------------------------------------

class TestTeamProcessDriveItem:
    """Tests for the team connector's _process_drive_item with shared drive awareness."""

    async def test_new_file_from_shared_drive(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "writer", "type": "user", "emailAddress": "user@example.com"},
            ],
        })

        metadata = _make_file_metadata(parents=["sd-1"])
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="sd-1",
            is_shared_drive=True,
        )

        assert result is not None
        assert result.is_new is True
        assert result.record.external_record_group_id == "sd-1"

    async def test_shared_with_me_detection(self, connector):
        connector.drive_data_source.permissions_list = AsyncMock(return_value={
            "permissions": [
                {"id": "p1", "role": "reader", "type": "user", "emailAddress": "reader@example.com"},
            ],
        })

        metadata = _make_file_metadata(
            shared=True,
            owners=[{"emailAddress": "owner@example.com"}],
            parents=["parent-folder"],
        )
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="reader@example.com",
            drive_id="drive-1",
            is_shared_drive=False,
        )

        assert result is not None
        assert result.record.shared_with_me_record_group_ids == ["0S:reader@example.com"]
        # Shared-with-me files get external_record_group_id set to None
        assert result.record.external_record_group_id is None


# ---------------------------------------------------------------------------
# _handle_drive_error
# ---------------------------------------------------------------------------

class TestHandleDriveError:
    """Tests for _handle_drive_error."""

    async def test_403_team_drive_membership_required(self, connector):
        from googleapiclient.errors import HttpError

        mock_resp = MagicMock()
        mock_resp.status = HttpStatusCode.FORBIDDEN.value
        http_error = HttpError(mock_resp, b"forbidden")
        http_error.error_details = [{"reason": "teamDriveMembershipRequired"}]

        should_continue = await connector._handle_drive_error(
            http_error, "Test Drive", "drive-1", "files"
        )
        assert should_continue is True

    async def test_generic_error_returns_true(self, connector):
        error = Exception("generic error")
        should_continue = await connector._handle_drive_error(
            error, "Test Drive", "drive-1", "files"
        )
        assert should_continue is True


# ---------------------------------------------------------------------------
# run_sync orchestration
# ---------------------------------------------------------------------------

class TestTeamRunSync:
    """Tests for the team connector's main run_sync orchestration."""

    async def test_run_sync_calls_all_steps(self, connector):
        with patch.object(connector, "_sync_users", new_callable=AsyncMock) as mock_users, \
             patch.object(connector, "_sync_user_groups", new_callable=AsyncMock) as mock_groups, \
             patch.object(connector, "_sync_record_groups", new_callable=AsyncMock) as mock_rg, \
             patch.object(connector, "_process_users_in_batches", new_callable=AsyncMock) as mock_batches, \
             patch(
                 "app.connectors.sources.google.drive.team.connector.load_connector_filters",
                 new_callable=AsyncMock,
                 return_value=(FilterCollection(), FilterCollection()),
             ):
            await connector.run_sync()

            mock_users.assert_called_once()
            mock_groups.assert_called_once()
            mock_rg.assert_called_once()
            mock_batches.assert_called_once()

    async def test_run_sync_propagates_errors(self, connector):
        with patch.object(
            connector, "_sync_users", new_callable=AsyncMock, side_effect=ValueError("api error")
        ), patch(
            "app.connectors.sources.google.drive.team.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(FilterCollection(), FilterCollection()),
        ):
            with pytest.raises(ValueError, match="api error"):
                await connector.run_sync()


# ---------------------------------------------------------------------------
# Date and extension filters (team connector has same logic)
# ---------------------------------------------------------------------------

class TestTeamDateFilters:
    """Tests for _pass_date_filters in team connector."""

    def test_folders_always_pass(self, connector):
        metadata = {
            "mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value,
            "createdTime": "2020-01-01T00:00:00Z",
        }
        assert connector._pass_date_filters(metadata) is True

    def test_no_filters_passes(self, connector):
        metadata = {"mimeType": "text/plain", "createdTime": "2025-01-01T00:00:00Z"}
        assert connector._pass_date_filters(metadata) is True


class TestTeamExtensionFilters:
    """Tests for _pass_extension_filter in team connector."""

    def test_folders_always_pass(self, connector):
        metadata = {"mimeType": MimeTypes.GOOGLE_DRIVE_FOLDER.value}
        assert connector._pass_extension_filter(metadata) is True

    def test_no_filter_passes(self, connector):
        metadata = {"mimeType": "text/plain", "fileExtension": "txt"}
        assert connector._pass_extension_filter(metadata) is True


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------

class TestTeamInit:
    """Tests for the team connector's init method."""

    async def test_init_returns_false_when_no_config(self, connector):
        connector.config_service.get_config = AsyncMock(return_value=None)
        result = await connector.init()
        assert result is False

    async def test_init_raises_when_no_auth(self, connector):
        connector.config_service.get_config = AsyncMock(return_value={"auth": {}})
        with pytest.raises(ValueError, match="Service account credentials not found"):
            await connector.init()

    async def test_init_raises_when_no_admin_email(self, connector):
        connector.config_service.get_config = AsyncMock(return_value={
            "auth": {"someKey": "someValue"},
        })
        with pytest.raises(ValueError, match="Admin email not found"):
            await connector.init()


class TestTeamDriveItemPeople:
    async def test_my_drive_file_carries_owner_author_and_last_modifier(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(
            owners=[{"displayName": "Alice", "emailAddress": "alice@example.com", "permissionId": "p-alice"}],
            parents=["folder-1"],
        )
        metadata["lastModifyingUser"] = {"displayName": "Bob", "emailAddress": "bob@example.com", "permissionId": "p-bob"}

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        record = result.record
        assert [o.email for o in record.owners] == ["alice@example.com"]
        assert record.authored_by is not None
        assert record.authored_by.source_id == "p-alice"
        assert record.last_modified_by is not None
        assert record.last_modified_by.email == "bob@example.com"

    async def test_shared_drive_file_has_no_author(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})
        metadata = _make_file_metadata(parents=["sd-1"], owners=[])
        metadata["driveId"] = "sd-1"
        metadata["lastModifyingUser"] = {"displayName": "Bob", "emailAddress": "bob@example.com", "permissionId": "p-bob"}

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="user@example.com", drive_id="sd-1", is_shared_drive=True
        )

        record = result.record
        assert record.authored_by is None
        assert record.owners == []
        assert record.last_modified_by is not None
        assert record.last_modified_by.source_id == "p-bob"


def _user_grant(pid: str, email: str, role: str, **extra) -> dict:
    return {"id": pid, "type": "user", "role": role, "emailAddress": email, **extra}


class TestTeamDriveItemSharedWith:
    """Who a file was shared with directly becomes record.shared_with; None when that cannot be told."""

    @staticmethod
    def _lists(by_file: dict[str, list[dict]]) -> tuple[Callable[..., Awaitable[dict]], list[str]]:
        calls: list[str] = []

        async def permissions_list(**params: object) -> dict:
            calls.append(params["fileId"])
            return {"permissions": by_file.get(params["fileId"], [])}

        return permissions_list, calls

    @staticmethod
    def _my_drive_file(**extra) -> dict:
        metadata = _make_file_metadata(
            owners=[{"displayName": "Alice", "emailAddress": "alice@example.com", "permissionId": "p-alice"}],
            parents=["folder-1"],
        )
        metadata["ownedByMe"] = True
        metadata.update(extra)
        return metadata

    async def test_a_my_drive_file_shared_with_one_person_names_them(self, connector) -> None:
        connector.drive_data_source.permissions_list, _ = self._lists({
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner"), _user_grant("p-bob", "bob@example.com", "writer")],
            "folder-1": [_user_grant("p-alice", "alice@example.com", "owner")],
        })

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert [(p.source_id, p.email) for p in result.record.shared_with] == [("p-bob", "bob@example.com")]

    async def test_a_grant_inherited_from_the_folder_is_not_shared_with(self, connector) -> None:
        bob = _user_grant("p-bob", "bob@example.com", "reader")
        connector.drive_data_source.permissions_list, _ = self._lists({
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner"), bob],
            "folder-1": [_user_grant("p-alice", "alice@example.com", "owner"), bob],
        })

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result.record.shared_with == []

    async def test_a_shared_drive_item_uses_permission_details(self, connector) -> None:
        connector.drive_data_source.permissions_list, calls = self._lists({"file-1": [
            _user_grant("p-bob", "bob@example.com", "writer", permissionDetails=[{"permissionType": "file", "inherited": False}]),
            _user_grant("p-cat", "cat@example.com", "reader", permissionDetails=[{"permissionType": "member", "inherited": True}]),
        ]})
        metadata = _make_file_metadata(parents=["sd-1"], owners=[])
        metadata["driveId"] = "sd-1"

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="user@example.com", drive_id="sd-1", is_shared_drive=True
        )

        assert [p.email for p in result.record.shared_with] == ["bob@example.com"]
        assert calls == ["file-1"]

    async def test_a_transient_parent_read_fails_the_item_so_it_is_read_again(self, connector) -> None:
        from googleapiclient.errors import HttpError

        async def permissions_list(**params: object) -> dict:
            if params["fileId"] == "folder-1":
                raise HttpError(MagicMock(status=503), b"backend error")
            return {"permissions": [_user_grant("p-alice", "alice@example.com", "owner"), _user_grant("p-bob", "bob@example.com", "writer")]}

        connector.drive_data_source.permissions_list = permissions_list
        connector._sync_ledger = MagicMock()

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result is None
        connector._sync_ledger.fail_item.assert_called_once_with("file-1")

    async def test_a_rate_limited_parent_read_is_not_taken_as_a_refusal(self, connector) -> None:
        from googleapiclient.errors import HttpError

        body = b'{"error": {"errors": [{"reason": "userRateLimitExceeded"}], "code": 403}}'

        async def permissions_list(**params: object) -> dict:
            if params["fileId"] == "folder-1":
                raise HttpError(MagicMock(status=403), body)
            return {"permissions": [_user_grant("p-alice", "alice@example.com", "owner")]}

        connector.drive_data_source.permissions_list = permissions_list
        connector._sync_ledger = MagicMock()

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result is None
        connector._sync_ledger.fail_item.assert_called_once_with("file-1")

    async def test_an_unreadable_parent_leaves_shared_with_unknown(self, connector) -> None:
        from googleapiclient.errors import HttpError

        denied = b'{"error": {"errors": [{"reason": "insufficientFilePermissions"}], "code": 403}}'

        async def permissions_list(**params: object) -> dict:
            if params["fileId"] == "folder-1":
                raise HttpError(MagicMock(status=403), denied)
            return {"permissions": [_user_grant("p-alice", "alice@example.com", "owner"), _user_grant("p-bob", "bob@example.com", "writer")]}

        connector.drive_data_source.permissions_list = permissions_list

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result.record.shared_with is None

    async def test_a_parent_403_with_no_known_reason_fails_the_item_so_it_is_read_again(self, connector) -> None:
        from googleapiclient.errors import HttpError

        async def permissions_list(**params: object) -> dict:
            if params["fileId"] == "folder-1":
                raise HttpError(MagicMock(status=403), b"forbidden")
            return {"permissions": [_user_grant("p-alice", "alice@example.com", "owner")]}

        connector.drive_data_source.permissions_list = permissions_list
        connector._sync_ledger = MagicMock()

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result is None
        connector._sync_ledger.fail_item.assert_called_once_with("file-1")
        assert ("alice@example.com", "folder-1") not in connector._parent_grant_cache

    async def test_a_later_read_without_an_address_keeps_the_one_an_earlier_read_gave(self, connector) -> None:
        """Drive leaves an address out of some members' lists; the same permission id is the same person."""
        lists = {
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner"), _user_grant("p-ext", "ext@other.test", "writer")],
            "folder-1": [_user_grant("p-alice", "alice@example.com", "owner")],
        }
        connector.drive_data_source.permissions_list, _ = self._lists(lists)
        first = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )
        lists["file-1"] = [_user_grant("p-alice", "alice@example.com", "owner"),
                           {"id": "p-ext", "type": "user", "role": "writer"}]
        metadata = self._my_drive_file(lastModifyingUser={"displayName": "Ext", "permissionId": "p-ext"})

        again = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert [p.email for p in first.record.shared_with] == ["ext@other.test"]
        assert [p.email for p in again.record.shared_with] == ["ext@other.test"]
        assert again.record.last_modified_by is not None and again.record.last_modified_by.email == "ext@other.test"

    async def test_a_hidden_owner_and_modifier_keep_their_stored_people_while_a_visible_sharee_is_linked(
        self, connector
    ) -> None:
        """A new sync knows no address yet: an id alone would be another node than the one stored by email."""
        connector.drive_data_source.permissions_list, _ = self._lists({
            "file-1": [{"id": "p-own", "type": "user", "role": "owner"},
                       _user_grant("p-bob", "bob@example.com", "writer")],
            "folder-1": [{"id": "p-own", "type": "user", "role": "owner"}],
        })
        connector._grant_emails_this_run = {}
        connector._shares_linked_this_run = {}
        hidden = {"displayName": "Own", "permissionId": "p-own"}
        metadata = self._my_drive_file(owners=[hidden], lastModifyingUser=hidden)

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        record = result.record
        assert [p.email for p in record.shared_with] == ["bob@example.com"]
        assert record.owners == [] and record.last_modified_by is None and record.authored_by is None
        assert sorted(record.people_unknown) == ["AUTHORED_BY", "LAST_MODIFIED_BY", "OWNED_BY"]

    async def test_a_later_sync_whose_read_hides_an_address_keeps_the_stored_shares(self, connector) -> None:
        """A new sync knows no address yet: the share stays on the person stored by email."""
        connector.drive_data_source.permissions_list, _ = self._lists({
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner"),
                       {"id": "p-ext", "type": "user", "role": "writer"}],
            "folder-1": [_user_grant("p-alice", "alice@example.com", "owner")],
        })
        connector._grant_emails_this_run = {}
        connector._shares_linked_this_run = {}

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result.record.shared_with is None

    async def test_in_a_limited_folder_every_grant_on_the_item_is_its_own(self, connector) -> None:
        bob = _user_grant("p-bob", "bob@example.com", "reader")
        connector.drive_data_source.permissions_list, calls = self._lists({
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner"), bob],
            "folder-1": [_user_grant("p-alice", "alice@example.com", "owner"), bob],
        })

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(inheritedPermissionsDisabled=True), user_id="u1",
            user_email="alice@example.com", drive_id="drive-1",
        )

        assert [p.email for p in result.record.shared_with] == ["bob@example.com"]
        assert "folder-1" not in calls

    async def test_a_sharee_who_cannot_see_the_parent_leaves_shared_with_unknown(self, connector) -> None:
        connector.drive_data_source.permissions_list, _ = self._lists({
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner"), _user_grant("p-bob", "bob@example.com", "writer")],
        })
        metadata = self._my_drive_file(ownedByMe=False)
        metadata.pop("parents")

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u2", user_email="bob@example.com", drive_id="drive-1"
        )

        assert result.record.shared_with is None

    async def test_an_owned_file_with_no_parent_counts_every_grant_as_direct(self, connector) -> None:
        connector.drive_data_source.permissions_list, _ = self._lists({
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner"), _user_grant("p-bob", "bob@example.com", "writer")],
        })
        metadata = self._my_drive_file()
        metadata.pop("parents")

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert [p.email for p in result.record.shared_with] == ["bob@example.com"]

    async def test_a_fallback_permission_read_leaves_shared_with_unknown(self, connector) -> None:
        connector._fetch_permissions = AsyncMock(return_value=(
            [Permission(email="alice@example.com", type=PermissionType.READ, entity_type=EntityType.USER)], True, [],
        ))

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result.record.shared_with is None

    async def test_parent_grants_are_read_once_per_folder_per_user(self, connector) -> None:
        connector.drive_data_source.permissions_list, calls = self._lists({
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner")],
            "file-2": [_user_grant("p-alice", "alice@example.com", "owner")],
            "file-3": [_user_grant("p-alice", "alice@example.com", "owner")],
            "folder-1": [_user_grant("p-alice", "alice@example.com", "owner")],
        })

        for file_id, email in (("file-1", "alice@example.com"), ("file-2", "alice@example.com"), ("file-3", "dan@example.com")):
            await connector._process_drive_item(
                metadata=self._my_drive_file(id=file_id), user_id="u1", user_email=email, drive_id="drive-1"
            )

        assert calls.count("folder-1") == 2

    async def test_a_parent_list_that_repeats_its_page_token_leaves_shared_with_unknown(self, connector) -> None:
        async def permissions_list(**params: object) -> dict:
            if params["fileId"] == "folder-1":
                return {"permissions": [_user_grant("p-alice", "alice@example.com", "owner")], "nextPageToken": "again"}
            return {"permissions": [_user_grant("p-alice", "alice@example.com", "owner"),
                                    _user_grant("p-bob", "bob@example.com", "writer")]}

        connector.drive_data_source.permissions_list = permissions_list

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result.record.shared_with is None

    async def test_every_read_writes_the_shares_it_read(self, connector) -> None:
        """Not left to an earlier read this run: that read's write may not have persisted."""
        connector.drive_data_source.permissions_list, _ = self._lists({
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner"), _user_grant("p-bob", "bob@example.com", "writer")],
            "folder-1": [_user_grant("p-alice", "alice@example.com", "owner")],
        })
        first = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        again = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert [p.email for p in first.record.shared_with] == ["bob@example.com"]
        assert [p.email for p in again.record.shared_with] == ["bob@example.com"]

    async def test_a_later_read_that_differs_in_the_same_run_is_still_applied(self, connector) -> None:
        lists = {
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner"), _user_grant("p-bob", "bob@example.com", "writer")],
            "folder-1": [_user_grant("p-alice", "alice@example.com", "owner")],
        }
        connector.drive_data_source.permissions_list, _ = self._lists(lists)
        await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )
        lists["file-1"] = [_user_grant("p-alice", "alice@example.com", "owner")]  # Bob unshared since

        later = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert later.record.shared_with == []

    async def test_someone_a_drive_restriction_cuts_out_is_not_shared_with(self, connector) -> None:
        from app.connectors.sources.google.drive.team.drive_access import (
            DrivePermissionBatch,
        )

        record = MagicMock(shared_with=None)
        batch = DrivePermissionBatch(
            [], saw_permission_details=True, grant_details_seen=True,
            user_grants=[_user_grant("p-in", "in@example.com", "reader", permissionDetails=[{"inherited": False}]),
                         _user_grant("p-out", "out@other.test", "reader", permissionDetails=[{"inherited": False}])],
            allowed_email=lambda email: email.endswith("@example.com"),
        )

        await connector._set_people_from_grants(record, {"id": "sd-file", "driveId": "sd-1"}, batch, "u@example.com", None)

        assert [p.email for p in record.shared_with] == ["in@example.com"]

    async def test_a_metadata_only_grant_is_not_shared_with(self, connector) -> None:
        connector.drive_data_source.permissions_list, _ = self._lists({
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner"),
                       _user_grant("p-bob", "bob@example.com", "reader", view="metadata")],
            "folder-1": [_user_grant("p-alice", "alice@example.com", "owner")],
        })

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result.record.shared_with == []

    async def test_a_manager_read_keeps_the_raw_grants_for_people(self, connector) -> None:
        from app.connectors.sources.google.drive.team.drive_access import (
            DrivePermissionBatch,
        )

        grants = [_user_grant("p-bob", "bob@example.com", "writer")]
        read = (DrivePermissionBatch([], saw_permission_details=True, user_grants=grants, grant_details_seen=True), False, [])
        connector._drive_member_email_list = AsyncMock(return_value=[])
        connector._read_as_drive_manager = AsyncMock(return_value=read)

        batch, _, _ = await connector._permissions_as_drive_manager("file-1", "sd-1", "user@example.com", {})

        assert batch.user_grants == grants
        assert batch.grant_details_seen is True

    async def test_a_reader_who_can_see_the_folder_still_leaves_my_drive_shares_unknown(self, connector) -> None:
        connector.drive_data_source.permissions_list, calls = self._lists({
            "file-1": [_user_grant("p-alice", "alice@example.com", "owner"), _user_grant("p-bob", "bob@example.com", "writer")],
            "folder-1": [_user_grant("p-alice", "alice@example.com", "owner")],
        })

        result = await connector._process_drive_item(
            metadata=self._my_drive_file(ownedByMe=False), user_id="u2", user_email="bob@example.com", drive_id="drive-1"
        )

        assert result.record.shared_with is None
        assert "folder-1" not in calls

    async def test_a_hidden_owner_email_is_filled_after_permissions_are_read(self, connector) -> None:
        connector.drive_data_source.permissions_list, _ = self._lists({
            "file-1": [_user_grant("01448", "test@ext.test", "owner")],
            "folder-1": [],
        })
        metadata = self._my_drive_file(owners=[{"displayName": "test", "permissionId": "01448"}], ownedByMe=False)

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result.record.owners[0].email == "test@ext.test"
        assert result.record.authored_by is not None and result.record.authored_by.email == "test@ext.test"


async def test_a_reindex_reads_folder_sharing_afresh(connector) -> None:
    connector._parent_grant_cache = {("alice@example.com", "folder-1"): []}

    await connector.reindex_records([])

    assert connector._parent_grant_cache == {}


def _drives(state: dict) -> dict:
    import json

    stored = state.get("foreign_shared_drives") or {}
    assert all(not isinstance(v, dict) for v in stored.values()), "a sync point holds no nested map"
    return json.loads(stored.get("drives") or "{}")


class _Everyone(frozenset):
    """Every address counts as a user the deployment syncs, unless a test narrows it."""

    def __contains__(self, _item: object) -> bool:
        return True


_EVERYONE = _Everyone()


class TestForeignSharedDrive:
    """A shared drive a user reaches that the domain's admin listing does not have (another organization's)."""

    FOREIGN = {"id": "0APG", "name": "Untitled shared drive"}

    async def test_a_drive_the_admin_opens_is_the_domains_only_when_its_listing_holds_it(self, connector) -> None:
        connector.drive_data_source.drives_get = AsyncMock(return_value={"id": "0APG", "name": "Bob's \\ 'plans'"})
        connector.drive_data_source.drives_list = AsyncMock(side_effect=[
            {"drives": [{"id": "other"}], "nextPageToken": "p2"}, {"drives": [{"id": "0APG"}]},
        ])
        assert await connector._admin_sees_drive("0APG") is True
        first = connector.drive_data_source.drives_list.await_args_list[0].kwargs
        assert first["useDomainAdminAccess"] is True and first["q"] == "name = 'Bob\\'s \\\\ \\'plans\\''"

        # Opened as a member of another organization's drive: the domain's listing does not have it.
        connector._foreign_drive_confirmed.clear()
        connector.drive_data_source.drives_list = AsyncMock(return_value={"drives": [{"id": "other"}]})
        assert await connector._admin_sees_drive("0APG") is False
        # Whether it was deleted is another question: a drive that answers is never taken for gone.
        assert await connector._shared_drive_exists("0APG") is True

        connector._foreign_drive_confirmed.clear()
        connector.drive_data_source.drives_list = AsyncMock(side_effect=RuntimeError("listing failed"))
        assert await connector._admin_sees_drive("0APG") is None

        # An answer without the drive's name cannot be looked up: not known, rather than taken for this domain's.
        connector._foreign_drive_confirmed.clear()
        connector.drive_data_source.drives_get = AsyncMock(return_value={"id": "0APG"})
        connector.drive_data_source.drives_list = AsyncMock()
        assert await connector._admin_sees_drive("0APG") is None
        connector.drive_data_source.drives_list.assert_not_awaited()

    async def test_a_drive_the_admin_cannot_open_is_not_the_domains(self, connector) -> None:
        from googleapiclient.errors import HttpError

        resp = MagicMock()
        resp.status = HttpStatusCode.NOT_FOUND.value
        connector.drive_data_source.drives_get = AsyncMock(side_effect=HttpError(resp, b"notFound"))
        connector.drive_data_source.drives_list = AsyncMock()
        connector._foreign_drive_confirmed.clear()
        assert await connector._admin_sees_drive("0APG") is False
        assert await connector._shared_drive_exists("0APG") is False
        connector.drive_data_source.drives_list.assert_not_awaited()

    @staticmethod
    def _store(connector) -> dict:
        state: dict = {}

        async def read(key: str) -> dict | None:
            return state.get(key)

        async def update(key: str, value: dict, *, unless_synced: bool = False) -> None:
            state[key] = value

        connector.drive_delta_sync_point.read_sync_point = AsyncMock(side_effect=read)
        connector.drive_delta_sync_point.update_sync_point = AsyncMock(side_effect=update)
        connector._shared_drives_listed = True
        connector._listed_shared_drive_ids = {"own-drive"}
        connector._active_member_emails = AsyncMock(return_value=_EVERYONE)
        # The admin cannot open it: another organization's drive.
        connector._shared_drive_exists = AsyncMock(return_value=False)
        # No records stored for it yet, so a leaver has no grants to remove.
        connector.data_entities_processor.get_record_group_by_external_id = AsyncMock(return_value=None)
        connector.data_entities_processor.get_roles_on_record = AsyncMock(return_value=(_EVERYONE, {}))
        return state

    @staticmethod
    def _user(email: str) -> AppUser:
        return AppUser(app_name=Connectors.GOOGLE_DRIVE_WORKSPACE, connector_id="conn-1", source_user_id=email,
                       org_id="org-123", email=email, full_name=email, is_active=True)

    @staticmethod
    def _last_group_write(connector) -> tuple:
        (pairs,), _ = connector.data_entities_processor.on_new_record_groups.await_args
        group, permissions = pairs[0]
        return group, sorted(p.email for p in permissions)

    @staticmethod
    def _next_run(connector) -> None:
        connector._foreign_drives_written = set()
        connector._foreign_drive_confirmed = {}
        connector._leaver_cleanup_failed = set()

    def test_a_member_only_grant_on_a_shared_drive_item_is_not_stored_on_the_item(self) -> None:
        """Why the files were unreachable: their members' access is meant to come from the drive's group."""
        from app.connectors.sources.google.drive.team.drive_access import (
            grants_to_store,
        )

        member = Permission(email="v@example.com", type=PermissionType.READ, entity_type=EntityType.USER)

        assert grants_to_store([member], [], saw_permission_details=True, inherited_permissions_disabled=False,
                               is_drive=False) == []

    async def test_a_drive_only_the_user_lists_gets_its_name_and_the_user(self, connector) -> None:
        self._store(connector)

        await connector._note_foreign_drives_reached(self._user("v@example.com"), [self.FOREIGN, {"id": "own-drive"}])

        group, members = self._last_group_write(connector)
        assert group.external_group_id == "0APG"
        assert group.name == "Untitled shared drive"
        assert group.group_type == RecordGroupType.DRIVE
        assert members == ["v@example.com"]
        connector.data_entities_processor.on_new_record_groups.assert_awaited_once()

    async def test_a_drive_the_admin_can_still_open_is_not_foreign(self, connector) -> None:
        """A short admin listing leaves one of this Workspace's drives out; its own grants must stay."""
        state = self._store(connector)
        connector._shared_drive_exists = AsyncMock(return_value=True)
        connector._domain_lists_drive = AsyncMock(return_value=True)

        await connector._note_foreign_drives_reached(self._user("v@example.com"), [self.FOREIGN])

        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()
        assert _drives(state) == {}

    async def test_a_drive_whose_owner_cannot_be_told_is_left_alone_this_run(self, connector) -> None:
        state = self._store(connector)
        connector._shared_drive_exists = AsyncMock(return_value=None)

        await connector._note_foreign_drives_reached(self._user("v@example.com"), [self.FOREIGN])

        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()
        assert _drives(state) == {}

    async def test_a_user_who_leaves_loses_only_their_grant(self, connector) -> None:
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        assert self._last_group_write(connector)[1] == ["b@example.com"]

    async def test_the_last_member_leaving_revokes_the_group_and_deletes_nothing(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])

        with patch(
            "app.connectors.sources.google.drive.team.connector.delete_shared_drive_records", new=AsyncMock()
        ) as delete:
            await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        assert self._last_group_write(connector)[1] == []
        delete.assert_not_awaited()
        assert _drives(state)["0APG"] == {"name": "Untitled shared drive", "members": []}

    async def test_a_member_who_rejoins_gets_the_group_back(self, connector) -> None:
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])

        assert self._last_group_write(connector)[1] == ["a@example.com"]

    async def test_a_member_who_is_no_longer_synced_is_dropped(self, connector) -> None:
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("gone@example.com"), [self.FOREIGN])
        connector._active_member_emails = AsyncMock(return_value={"b@example.com"})

        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])

        assert self._last_group_write(connector)[1] == ["b@example.com"]

    async def test_the_last_eligible_member_leaving_the_deployment_is_revoked_once_a_run(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        connector._active_member_emails = AsyncMock(return_value=set())

        await connector._prune_foreign_drives()

        assert self._last_group_write(connector)[1] == []
        assert _drives(state)["0APG"]["members"] == []

    async def test_a_run_with_no_user_to_sync_still_prunes_the_foreign_drives(self, connector) -> None:
        connector._get_users_to_sync = AsyncMock(return_value=[])
        connector._prune_foreign_drives = AsyncMock()

        await connector._process_users_in_batches([])

        connector._prune_foreign_drives.assert_awaited_once()

    async def test_a_cut_user_listing_prunes_nobody(self, connector) -> None:
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("z@example.com"), [self.FOREIGN])
        connector._active_member_emails = AsyncMock(return_value={"b@example.com"})
        connector._listing_cut = True

        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])

        assert self._last_group_write(connector)[1] == ["b@example.com", "z@example.com"]

    async def test_the_run_prune_keeps_everyone_on_a_cut_user_listing(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        connector._active_member_emails = AsyncMock(return_value=set())
        connector._listing_cut = True
        connector.data_entities_processor.on_new_record_groups.reset_mock()

        await connector._prune_foreign_drives()

        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()
        assert _drives(state)["0APG"]["members"] == ["a@example.com"]

    async def test_a_join_whose_group_write_fails_is_stored_and_written_again(self, connector) -> None:
        """The membership is stored before the write; the failed write grants nobody, and is retried."""
        state = self._store(connector)
        connector._sync_ledger = MagicMock()
        connector.data_entities_processor.on_new_record_groups = AsyncMock(side_effect=RuntimeError("store down"))

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])

        connector._sync_ledger.note_incomplete.assert_called_once()
        assert _drives(state)["0APG"]["members"] == ["a@example.com"]
        connector.data_entities_processor.on_new_record_groups = AsyncMock()
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        assert self._last_group_write(connector)[1] == ["a@example.com"]

    async def test_a_leave_whose_group_write_fails_is_stored_as_revoked_and_written_again(self, connector) -> None:
        """No later rewrite can start from a membership that still holds the leaver."""
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        connector._sync_ledger = MagicMock()
        connector.data_entities_processor.on_new_record_groups = AsyncMock(side_effect=RuntimeError("store down"))

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        assert _drives(state)["0APG"]["members"] == ["b@example.com"]
        assert _drives(state)["0APG"]["leavers"] == ["a@example.com"]
        connector.data_entities_processor.on_new_record_groups = AsyncMock()
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        assert self._last_group_write(connector)[1] == ["b@example.com"]
        assert _drives(state)["0APG"].get("leavers", []) == []

    async def test_one_drives_failed_write_leaves_the_others_written(self, connector) -> None:
        state = self._store(connector)
        other = {"id": "0BXX", "name": "Partner drive"}
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN, other])
        self._next_run(connector)

        async def write(pairs: list) -> None:
            if pairs[0][0].external_group_id == "0BXX":
                raise RuntimeError("store down")

        connector._sync_ledger = MagicMock()
        connector.data_entities_processor.on_new_record_groups = AsyncMock(side_effect=write)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        assert _drives(state)["0APG"]["members"] == [] and _drives(state)["0BXX"]["members"] == []
        assert "0APG" in connector._foreign_drives_written and "0BXX" not in connector._foreign_drives_written

    async def test_concurrent_user_syncs_keep_both_members(self, connector) -> None:
        state = self._store(connector)
        read = connector.drive_delta_sync_point.read_sync_point.side_effect

        async def slow_read(key: str) -> dict | None:
            value = await read(key)
            await asyncio.sleep(0)
            return value

        connector.drive_delta_sync_point.read_sync_point = AsyncMock(side_effect=slow_read)

        await asyncio.gather(
            connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN]),
            connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN]),
        )

        assert sorted(_drives(state)["0APG"]["members"]) == ["a@example.com", "b@example.com"]

    async def test_an_admin_listed_drive_is_never_treated_as_foreign(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        connector._listed_shared_drive_ids = {"own-drive", "0APG"}
        connector.data_entities_processor.on_new_record_groups.reset_mock()
        self._next_run(connector)

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()
        assert _drives(state) == {}

    async def test_a_reached_drive_is_written_once_a_run_so_a_full_sync_keeps_it(self, connector) -> None:
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        connector.data_entities_processor.on_new_record_groups.reset_mock()
        connector.drive_delta_sync_point.update_sync_point.reset_mock()

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()

        self._next_run(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])

        assert self._last_group_write(connector)[1] == ["a@example.com"]
        connector.drive_delta_sync_point.update_sync_point.assert_not_awaited()

    async def test_a_leaver_loses_their_own_grants_on_the_drive_except_files_shared_with_them(self, connector) -> None:
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        groups = {"0APG": MagicMock(id="group-d"), "0S:a@example.com": MagicMock(id="swm-a")}
        records = [MagicMock(id="rec-1"), MagicMock(id="rec-2")]
        dep = connector.data_entities_processor
        dep.get_record_group_by_external_id = AsyncMock(side_effect=lambda _c, ext: groups.get(ext))
        dep.get_records_by_status = AsyncMock(side_effect=[records, []])
        dep.record_in_group = AsyncMock(side_effect=lambda record_id, group_id: (record_id, group_id) == ("rec-2", "swm-a"))
        dep.delete_permission_from_record = AsyncMock()

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        assert self._last_group_write(connector)[1] == ["b@example.com"]
        dep.delete_permission_from_record.assert_awaited_once_with("rec-1", "a@example.com", connector.connector_id)

    async def test_a_leaver_loses_their_grant_on_a_trashed_file_too(self, connector) -> None:
        """Restored, a trashed file would come back still granting the leaver."""
        from app.services.graph_db.common.record_visibility import RecordVisibility

        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        dep = connector.data_entities_processor
        dep.get_record_group_by_external_id = AsyncMock(side_effect=lambda _c, ext: MagicMock(id="group-d") if ext == "0APG" else None)
        dep.get_records_by_status = AsyncMock(side_effect=[[MagicMock(id="trashed-1")], []])
        dep.delete_permission_from_record = AsyncMock()

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        assert dep.get_records_by_status.await_args.kwargs["visibility"] is RecordVisibility.ALL
        dep.delete_permission_from_record.assert_awaited_once_with("trashed-1", "a@example.com", connector.connector_id)

    async def test_a_leaver_whose_grants_cannot_be_cleared_stays_pending(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        connector._sync_ledger = MagicMock()
        dep = connector.data_entities_processor
        dep.get_record_group_by_external_id = AsyncMock(side_effect=RuntimeError("graph down"))

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        assert _drives(state)["0APG"]["members"] == []
        assert _drives(state)["0APG"]["leavers"] == ["a@example.com"]
        connector._sync_ledger.note_incomplete.assert_called_once()

    async def test_a_stored_drive_the_admin_can_open_is_dropped_without_a_write(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        self._next_run(connector)
        connector._shared_drive_exists = AsyncMock(return_value=True)
        connector._domain_lists_drive = AsyncMock(return_value=True)
        connector.data_entities_processor.on_new_record_groups.reset_mock()

        await connector._note_foreign_drives_reached(self._user("b@example.com"), [])

        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()
        assert _drives(state) == {}

    async def test_a_stored_drive_whose_owner_cannot_be_told_is_left_as_stored(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        self._next_run(connector)
        connector._shared_drive_exists = AsyncMock(return_value=None)
        connector.data_entities_processor.on_new_record_groups.reset_mock()

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()
        assert _drives(state)["0APG"]["members"] == ["a@example.com"]

    async def test_a_limited_item_keeps_the_viewers_own_grant(self, connector) -> None:
        """A limited item inherits nothing from the drive: the reader's own grant is all the access it has."""
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("viewer@example.com"), [self.FOREIGN])
        connector._fetch_permissions = AsyncMock(return_value=(
            [Permission(email="viewer@example.com", type=PermissionType.READ, entity_type=EntityType.USER)], True, [],
        ))
        existing = MagicMock(id="rec-1", external_record_group_id="0APG", parent_external_record_id=None)
        dep = connector.data_entities_processor
        dep.get_record_by_external_id = AsyncMock(return_value=existing)
        dep.get_roles_on_record = AsyncMock(return_value=({}, {}))
        dep.add_permission_to_record = AsyncMock()
        dep.delete_permission_from_record = AsyncMock()
        metadata = _make_file_metadata(parents=["0APG"], owners=[])
        metadata["driveId"] = "0APG"
        metadata["inheritedPermissionsDisabled"] = True

        await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="0APG", is_shared_drive=True
        )

        dep.delete_permission_from_record.assert_not_awaited()

    def _viewer_item(self, connector, *, parents: list[str], records: dict) -> dict:
        connector._fetch_permissions = AsyncMock(return_value=(
            [Permission(email="viewer@example.com", type=PermissionType.READ, entity_type=EntityType.USER)], True, [],
        ))
        dep = connector.data_entities_processor
        dep.get_record_by_external_id = AsyncMock(side_effect=lambda connector_id=None, external_record_id=None, **_: records.get(external_record_id))
        dep.get_roles_on_record = AsyncMock(return_value=({}, {}))
        dep.add_permission_to_record = AsyncMock()
        dep.delete_permission_from_record = AsyncMock()
        metadata = _make_file_metadata(parents=parents, owners=[])
        metadata["driveId"] = "0APG"
        connector.drive_data_source.files_get = AsyncMock(return_value=metadata)  # asked by id, Drive says the same
        return metadata

    async def test_below_a_limited_folder_the_viewer_keeps_their_own_grant(self, connector) -> None:
        """A limited folder above cuts the drive's group off: their own grant is all the access they have."""
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("viewer@example.com"), [self.FOREIGN])
        limited = MagicMock(id="rec-L", parent_external_record_id=None)
        item = MagicMock(id="rec-1", external_record_group_id="0APG", parent_external_record_id="folder-L")
        metadata = self._viewer_item(connector, parents=["folder-L"], records={"file-1": item, "folder-L": limited})
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(
            side_effect=lambda _collection, record_id, **_: record_id != "rec-L"
        )

        await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="0APG", is_shared_drive=True
        )

        connector.data_entities_processor.delete_permission_from_record.assert_not_awaited()
        connector.data_entities_processor.add_permission_to_record.assert_awaited_once()

    async def test_a_revoked_leaver_is_not_written_back_while_their_file_grants_wait(self, connector) -> None:
        """The group revocation is stored once written; a failed file cleanup is retried, not undone."""
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        connector._sync_ledger = MagicMock()
        dep = connector.data_entities_processor
        dep.get_record_group_by_external_id = AsyncMock(side_effect=RuntimeError("graph down"))

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])
        assert _drives(state)["0APG"]["members"] == ["b@example.com"]
        assert _drives(state)["0APG"]["leavers"] == ["a@example.com"]

        self._next_run(connector)
        dep.get_record_group_by_external_id = AsyncMock(return_value=None)
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])

        assert self._last_group_write(connector)[1] == ["b@example.com"]
        assert _drives(state)["0APG"]["members"] == ["b@example.com"]
        assert _drives(state)["0APG"].get("leavers", []) == []

    @pytest.mark.parametrize("written", [True, False], ids=["group-written", "group-write-failed"])
    async def test_the_records_of_a_drive_nobody_reaches_are_kept_from_the_cleanup(self, connector, written) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])
        assert _drives(state)["0APG"]["members"] == []
        if not written:
            connector._foreign_drives_written.discard("0APG")
        dep = connector.data_entities_processor
        dep.get_record_group_by_external_id = AsyncMock(return_value=MagicMock(id="group-d"))
        dep.get_records_by_status = AsyncMock(side_effect=[[MagicMock(id="rec-1", external_record_id="file-1")]])
        dep.note_kept_records = MagicMock()
        connector._sync_ledger = MagicMock()

        kept = await connector._keep_memberless_foreign_drive_records(reconcile=True, full_sync=True)

        assert kept == 1
        connector._sync_ledger.see.assert_called_once_with("file-1")
        dep.note_kept_records.assert_called_once_with(connector.connector_id, ["rec-1"], access_read=written)

    async def test_the_records_of_a_drive_with_members_are_left_to_their_reads(self, connector) -> None:
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        dep = connector.data_entities_processor
        dep.get_records_by_status = AsyncMock()
        connector._sync_ledger = MagicMock()

        assert await connector._keep_memberless_foreign_drive_records(reconcile=True, full_sync=True) == 0
        dep.get_records_by_status.assert_not_awaited()

    async def test_a_viewer_whose_listing_hides_the_parent_keeps_their_own_grant(self, connector) -> None:
        """Drive leaves `parents` out when the reader cannot see the folder: that is not the drive's root."""
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("viewer@example.com"), [self.FOREIGN])
        item = MagicMock(id="rec-1", external_record_group_id="0APG", parent_external_record_id=None)
        metadata = self._viewer_item(connector, parents=["x"], records={"file-1": item})
        del metadata["parents"]

        await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="0APG", is_shared_drive=True
        )

        connector.data_entities_processor.delete_permission_from_record.assert_not_awaited()

    async def test_a_failed_read_of_who_is_active_prunes_nobody(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        connector._active_member_emails = AsyncMock(side_effect=RuntimeError("graph down"))
        connector.data_entities_processor.on_new_record_groups.reset_mock()

        with pytest.raises(RuntimeError):
            await connector._reconcile_foreign_drives("b@example.com", {"0APG": "Untitled shared drive"})

        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()
        assert _drives(state)["0APG"]["members"] == ["a@example.com", "b@example.com"]

    async def test_a_suspended_member_is_pruned_even_on_a_cut_listing(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        self._next_run(connector)
        connector._listing_cut = True
        connector._is_inactive_email = MagicMock(side_effect=lambda e: e == "a@example.com")

        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])

        assert self._last_group_write(connector)[1] == ["b@example.com"]
        assert _drives(state)["0APG"]["members"] == ["b@example.com"]

    @pytest.mark.parametrize(("answer", "opens"), [
        ({"mimeType": "application/vnd.google-apps.folder", "capabilities": {"canListChildren": False}}, False),
        ({"mimeType": "application/vnd.google-apps.folder", "capabilities": {"canListChildren": True}}, True),
        ({"mimeType": "application/pdf", "capabilities": {}}, True),
        ({"mimeType": "application/pdf", "trashed": True}, True),
    ])
    async def test_a_leaver_opens_a_folder_only_when_they_can_list_it(self, connector, answer, opens) -> None:
        """A limited folder shows its name to people it cuts out: that is not access to what is in it."""
        source = MagicMock()
        source.files_get = AsyncMock(return_value={"id": "f", **answer})
        connector._build_user_drive_data_source = AsyncMock(return_value=source)

        result = await connector._leaver_still_opens(MagicMock(external_record_id="f"), self._user("a@example.com"), {})

        assert result is opens
        assert "capabilities/canListChildren" in source.files_get.await_args.kwargs["fields"]

    async def test_a_leaver_the_file_is_gone_for_does_not_open_it(self, connector) -> None:
        from googleapiclient.errors import HttpError

        source = MagicMock()
        source.files_get = AsyncMock(side_effect=HttpError(MagicMock(status=404), b"not found"))
        connector._build_user_drive_data_source = AsyncMock(return_value=source)

        assert await connector._leaver_still_opens(MagicMock(external_record_id="f"), self._user("a@example.com"), {}) is False

    async def test_a_leaver_who_still_opens_a_file_keeps_their_grant_on_it(self, connector) -> None:
        """A share of their own on it (below a limited folder, say) outlasts their leaving the drive."""
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        connector.synced_users = [self._user("a@example.com")]
        dep = connector.data_entities_processor
        dep.get_record_group_by_external_id = AsyncMock(side_effect=lambda _c, ext: MagicMock(id="group-d") if ext == "0APG" else None)
        dep.get_records_by_status = AsyncMock(side_effect=[[MagicMock(id="shared-1"), MagicMock(id="gone-1")], []])
        dep.delete_permission_from_record = AsyncMock()
        connector._leaver_still_opens = AsyncMock(side_effect=lambda record, *_: record.id == "shared-1")

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        dep.delete_permission_from_record.assert_awaited_once_with("gone-1", "a@example.com", connector.connector_id)

    async def test_a_foreign_folder_turning_limited_is_queued_for_its_members_check(self, connector) -> None:
        self._store(connector)
        existing = MagicMock(id="rec-F", external_record_group_id="0APG", parent_external_record_id=None)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=True)
        connector._fetch_permissions = AsyncMock(return_value=([], True, []))
        metadata = _make_file_metadata(file_id="folder-F", mime_type="application/vnd.google-apps.folder",
                                       parents=["0APG"], owners=[])
        metadata["driveId"] = "0APG"
        metadata["inheritedPermissionsDisabled"] = True

        await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="0APG", is_shared_drive=True
        )

        assert connector._foreign_limited_folders == {("0APG", "folder-F")}

    def _limited_tree(self, connector) -> MagicMock:
        dep = connector.data_entities_processor
        folder = MagicMock(id="rec-F", external_record_id="folder-F", mime_type="application/vnd.google-apps.folder")
        child = MagicMock(id="rec-1", external_record_id="file-1", mime_type="application/pdf")
        dep.get_record_by_external_id = AsyncMock(return_value=folder)
        dep.get_records_by_parent = AsyncMock(side_effect=lambda _c, parent, **_: [child] if parent == "folder-F" else [])
        dep.get_roles_on_record = AsyncMock(return_value=({"a@example.com": "READER", "b@example.com": "READER",
                                                           "outsider@x.test": "READER"}, {}))
        dep.delete_permission_from_record = AsyncMock()
        connector.synced_users = [self._user("a@example.com"), self._user("b@example.com")]
        return dep

    async def test_a_limited_folders_members_keep_a_grant_only_where_google_says_they_open(self, connector) -> None:
        """A share of their own keeps it; a member the folder cut out loses theirs, on it and below it."""
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        dep = self._limited_tree(connector)
        connector._leaver_still_opens = AsyncMock(side_effect=lambda record, user, _s: user.email == "b@example.com")
        connector._foreign_limited_folders = {("0APG", "folder-F")}

        await connector._check_foreign_limited_subtrees()

        deleted = sorted(c.args[:2] for c in dep.delete_permission_from_record.await_args_list)
        assert deleted == [("rec-1", "a@example.com"), ("rec-F", "a@example.com")]
        assert json.loads(state["foreign_limited_subtrees"]["folders"]) == []

    async def test_a_limited_folder_whose_check_fails_is_kept_for_the_next_run(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        self._limited_tree(connector)
        connector._leaver_still_opens = AsyncMock(side_effect=RuntimeError("quota"))
        connector._sync_ledger = MagicMock()
        connector._foreign_limited_folders = {("0APG", "folder-F")}

        await connector._check_foreign_limited_subtrees()

        assert json.loads(state["foreign_limited_subtrees"]["folders"]) == [["0APG", "folder-F"]]
        connector._sync_ledger.note_incomplete.assert_called()

    async def test_one_failed_probe_does_not_stop_the_other_members_check(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        dep = self._limited_tree(connector)
        connector._sync_ledger = MagicMock()

        async def probe(record: object, user: AppUser, _s: object) -> bool:
            if user.email == "a@example.com":
                raise RuntimeError("quota")
            return False

        connector._leaver_still_opens = AsyncMock(side_effect=probe)
        connector._foreign_limited_folders = {("0APG", "folder-F")}

        await connector._check_foreign_limited_subtrees()

        deleted = sorted(c.args[:2] for c in dep.delete_permission_from_record.await_args_list)
        assert deleted == [("rec-1", "b@example.com"), ("rec-F", "b@example.com")]
        assert json.loads(state["foreign_limited_subtrees"]["folders"]) == [["0APG", "folder-F"]]

    async def test_a_member_a_cut_listing_left_out_keeps_the_folder_pending(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        dep = self._limited_tree(connector)
        connector.synced_users = [self._user("b@example.com")]
        connector._listing_cut = True
        connector._leaver_still_opens = AsyncMock(return_value=False)
        connector._foreign_limited_folders = {("0APG", "folder-F")}

        await connector._check_foreign_limited_subtrees()

        assert {c.args[1] for c in dep.delete_permission_from_record.await_args_list} == {"b@example.com"}
        assert json.loads(state["foreign_limited_subtrees"]["folders"]) == [["0APG", "folder-F"]]

    async def test_a_folder_turning_limited_is_stored_before_its_inheritance_changes(self, connector) -> None:
        state = self._store(connector)
        existing = MagicMock(id="rec-F", external_record_group_id="0APG", parent_external_record_id=None)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=True)
        order: list[str] = []
        connector.data_entities_processor.stop_inheriting_permissions = AsyncMock(side_effect=lambda *_: order.append("stop"))
        real_update = connector.drive_delta_sync_point.update_sync_point.side_effect

        async def update(key: str, value: dict, *, unless_synced: bool = False) -> None:
            order.append(key)
            await real_update(key, value)

        connector.drive_delta_sync_point.update_sync_point = AsyncMock(side_effect=update)
        connector._fetch_permissions = AsyncMock(return_value=([], True, []))
        metadata = _make_file_metadata(file_id="folder-F", mime_type="application/vnd.google-apps.folder",
                                       parents=["0APG"], owners=[])
        metadata["driveId"] = "0APG"
        metadata["inheritedPermissionsDisabled"] = True

        await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="0APG", is_shared_drive=True
        )

        assert order.index("foreign_limited_subtrees") < order.index("stop")
        assert json.loads(state["foreign_limited_subtrees"]["folders"]) == [["0APG", "folder-F"]]

    async def test_a_rejoining_member_loses_their_old_cleanup_cursor(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        state["foreign_shared_drives"] = {"drives": json.dumps({"0APG": {
            "name": "Untitled shared drive", "members": [], "leavers": ["a@example.com"],
            "cursors": {"a@example.com": "r2"},
        }})}
        self._next_run(connector)
        connector._leaver_cleanup_failed = {("0APG", "a@example.com")}

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])

        assert "cursors" not in _drives(state)["0APG"]
        assert _drives(state)["0APG"]["members"] == ["a@example.com"]

    async def test_an_item_moved_to_another_drive_does_not_reuse_the_old_drives_inheritance(self, connector) -> None:
        """Hung off the new drive's group with a hidden parent, every member there would reach it."""
        self._store(connector)
        item = MagicMock(id="rec-1", external_record_group_id="0OLD", parent_external_record_id="old-folder",
                         parent_record_type=RecordType.FILE, record_name="test.txt")
        metadata = self._viewer_item(connector, parents=["x"], records={"file-1": item})
        del metadata["parents"]
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=True)

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="0APG", is_shared_drive=True
        )

        assert result.record.inherit_permissions is False

    async def test_a_new_file_a_foreign_drives_viewer_cannot_read_the_sharing_of_inherits_nothing(self, connector) -> None:
        """Its access is each opener's own grant, until a member who reads its sharing writes where it sits."""
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("viewer@example.com"), [self.FOREIGN])
        metadata = self._viewer_item(connector, parents=["folder-F"], records={})
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=False)

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="0APG", is_shared_drive=True
        )

        assert result.record.inherit_permissions is False
        assert [p.email for p in result.new_permissions] == ["viewer@example.com"]

    async def test_a_my_drive_file_shared_with_a_viewer_keeps_its_folder(self, connector) -> None:
        """Filed under no group on a grantee's pass, it is not a move: a hidden parent keeps its folder. It inherits
        nothing from there: a My Drive list names everyone (``item_inherits_parent``)."""
        self._store(connector)
        item = MagicMock(id="rec-1", external_record_group_id="owner-drive", parent_external_record_id="folder-O",
                         parent_record_type=RecordType.FILE, record_name="test.txt")
        metadata = self._viewer_item(connector, parents=["x"], records={"file-1": item})
        del metadata["parents"]
        del metadata["driveId"]
        metadata["owners"] = [{"displayName": "Owner", "emailAddress": "owner@example.com", "permissionId": "p-own"}]
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=False)

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="u1"
        )

        assert result.record.parent_external_record_id == "folder-O"
        assert result.record.inherit_permissions is False

    async def test_a_viewer_only_foreign_folder_turning_limited_is_checked_once(self, connector) -> None:
        """A folder only Viewers wrote has no inherit edge to lose, so the folders known to be limited are stored."""
        state = self._store(connector)
        existing = MagicMock(id="rec-F", external_record_group_id="0APG", parent_external_record_id=None)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=False)
        connector._fetch_permissions = AsyncMock(return_value=([], True, []))

        def folder(limited: bool) -> dict:
            metadata = _make_file_metadata(file_id="folder-F", mime_type="application/vnd.google-apps.folder",
                                           parents=["0APG"], owners=[])
            metadata["driveId"] = "0APG"
            metadata["inheritedPermissionsDisabled"] = limited
            return metadata

        async def read(limited: bool) -> None:
            connector._foreign_limited_folders = set()
            await connector._process_drive_item(
                metadata=folder(limited), user_id="u1", user_email="viewer@example.com", drive_id="0APG",
                is_shared_drive=True,
            )

        await read(True)
        assert connector._foreign_limited_folders == {("0APG", "folder-F")}
        assert json.loads(state["foreign_limited_subtrees"]["known"]) == [["0APG", "folder-F"]]
        await read(True)
        assert connector._foreign_limited_folders == set()
        await read(False)
        assert json.loads(state["foreign_limited_subtrees"]["known"]) == []
        await read(True)
        assert connector._foreign_limited_folders == {("0APG", "folder-F")}

    async def test_a_limited_foreign_folder_whose_check_could_not_be_saved_is_found_again(self, connector) -> None:
        state = self._store(connector)
        existing = MagicMock(id="rec-F", external_record_group_id="0APG", parent_external_record_id=None)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        # The failed read already took its inherit edge away.
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=False)
        connector._fetch_permissions = AsyncMock(return_value=([], True, []))
        connector._foreign_limited_folders = set()
        metadata = _make_file_metadata(file_id="folder-F", mime_type="application/vnd.google-apps.folder",
                                       parents=["0APG"], owners=[])
        metadata.update(driveId="0APG", inheritedPermissionsDisabled=True)

        async def read() -> object:
            return await connector._process_drive_item(
                metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="0APG", is_shared_drive=True,
            )

        save = connector.drive_delta_sync_point.update_sync_point
        connector.drive_delta_sync_point.update_sync_point = AsyncMock(side_effect=RuntimeError("store down"))
        assert await read() is None
        assert connector._foreign_limited_folders == set() and not state
        connector.drive_delta_sync_point.update_sync_point = save
        assert await read() is not None
        assert connector._foreign_limited_folders == {("0APG", "folder-F")}
        assert json.loads(state["foreign_limited_subtrees"]["folders"]) == [["0APG", "folder-F"]]

    async def test_a_file_far_below_a_foreign_drive_is_kept_while_another_member_opens_it(self, connector) -> None:
        """The graph names the holders eight folders up at most, so the drive's stored members are asked too."""
        state = self._store(connector)
        state["foreign_shared_drives"] = {"drives": json.dumps({"0APG": {"members": ["a@example.com", "b@example.com"]}})}
        a, b = self._user("a@example.com"), self._user("b@example.com")
        connector.synced_users = [a, b]
        connector._synced_user_emails = AsyncMock(return_value={"a@example.com", "b@example.com"})
        processor = connector.data_entities_processor
        processor.get_users_with_permission_to_node = AsyncMock(return_value=[])
        processor.get_groups_with_permission_to_node = AsyncMock(return_value=[])
        connector._user_can_open = AsyncMock(return_value=True)
        deep = MagicMock(id="rec-deep", external_record_group_id="0APG")

        assert await connector._another_synced_user_can_open(deep, a, {}) is True
        assert [call.args[1] for call in connector._user_can_open.await_args_list] == [b]
        connector._user_can_open = AsyncMock(return_value=False)
        assert await connector._another_synced_user_can_open(deep, a, {}) is False

    @pytest.mark.parametrize(("answers", "kept"), [
        ({"a": 403, "b": 403}, None), ({"a": 403, "b": 404}, False), ({"a": 404, "b": 404}, False), ({"a": 403, "b": 200}, True),
        # "other" is no member of the drive: while there is somebody like that, only they answer for the audience.
        ({"a": 404, "b": 404, "other": 403}, None), ({"a": 403, "b": 403, "other": 404}, False),
    ])
    async def test_a_foreign_drives_member_who_is_refused_does_not_speak_for_an_audience(
        self, connector, answers: dict, kept: bool | None,
    ) -> None:
        """"a" and "b" are stored members of the drive, and no grant names them."""
        from googleapiclient.errors import HttpError

        state = self._store(connector)
        state["foreign_shared_drives"] = {"drives": json.dumps({"0APG": {"members": ["a@example.com", "b@example.com"]}})}
        users = [self._user(f"{name}@example.com") for name in answers]
        connector.synced_users = users
        connector._synced_user_emails = AsyncMock(return_value={u.email for u in users})
        connector._listing_cut = False
        connector._audience_members = {ALL_MEMBERS_GROUP_ID: {u.email for u in users}}
        processor = connector.data_entities_processor
        processor.get_users_with_permission_to_node = AsyncMock(return_value=[])
        processor.get_groups_with_permission_to_node = AsyncMock(return_value=[MagicMock(source_user_group_id=ALL_MEMBERS_GROUP_ID)])

        async def source(user: AppUser) -> MagicMock:
            status = answers[user.email.split("@")[0]]
            reason = "insufficientFilePermissions" if status == 403 else "notFound"
            error = HttpError(MagicMock(status=status), json.dumps(
                {"error": {"code": status, "errors": [{"reason": reason}]}}).encode())
            return MagicMock(files_get=AsyncMock(return_value={"id": "f"}, side_effect=None if status == 200 else error))

        connector._build_user_drive_data_source = AsyncMock(side_effect=source)
        record = MagicMock(id="rec-1", external_record_id="f", external_record_group_id="0APG", record_name="f.txt")
        # A removal, somebody no longer listed, and a move ask alike; the move takes an unread group as undecided.
        for undecided in (False, True):
            if kept is None:
                with pytest.raises(_RemovalUndecided):
                    await connector._another_synced_user_can_open(record, None, {}, unknown_is_undecided=undecided)
            else:
                assert await connector._another_synced_user_can_open(record, None, {}, unknown_is_undecided=undecided) is kept

    def _own_drive_viewer(self, connector, existing: MagicMock, *, inherits: bool) -> dict:
        """A Viewer's read of an item in a drive this Workspace holds, whose sharing no Manager can read."""
        self._store(connector)
        metadata = self._viewer_item(connector, parents=["x"], records={"file-1": existing})
        metadata["driveId"] = "own-drive"
        del metadata["parents"]
        connector._drive_sharing_readers = AsyncMock(return_value=set())
        connector._permissions_as_drive_manager = AsyncMock(return_value=None)
        connector._is_drive_member = AsyncMock(return_value=True)
        connector._drive_role_of = AsyncMock(return_value=PermissionType.READ.value)
        connector._drop_grants_the_drive_keeps_out = AsyncMock()
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=inherits)
        return metadata

    @pytest.mark.parametrize(("group", "parent"), [("0OLD", "old-folder"), ("own-drive", None)],
                             ids=["the-move-itself", "a-later-viewer-pass"])
    async def test_an_item_moved_into_an_own_drive_with_its_parent_hidden_does_not_start_inheriting(
        self, connector, group, parent
    ) -> None:
        """Its place is unknown: hung off the drive's group it would skip a limited folder above it."""
        existing = MagicMock(id="rec-1", external_record_group_id=group, parent_external_record_id=parent,
                             parent_record_type=None, record_name="test.txt")
        metadata = self._own_drive_viewer(connector, existing, inherits=False)

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="own-drive", is_shared_drive=True
        )

        assert result.record.parent_external_record_id is None
        assert result.record.inherit_permissions is False
        connector.data_entities_processor.delete_permission_from_record.assert_not_awaited()
        connector.data_entities_processor.add_permission_to_record.assert_awaited_once()

    @pytest.mark.parametrize(("shown", "folder"), [(["folder-F"], "folder-F"), (_NoFolder.NOT_SHOWN, None)],
                             ids=["one-of-the-folder-is-shown-it-there", "nobody-is"])
    async def test_an_own_drives_item_with_a_known_folder_reads_through_the_drive_while_shown_there(
        self, connector, shown, folder
    ) -> None:
        existing = MagicMock(id="rec-1", external_record_group_id="own-drive", parent_external_record_id="folder-F",
                             parent_record_type=RecordType.FILE, record_name="test.txt")
        metadata = self._own_drive_viewer(connector, existing, inherits=False)
        # A member is not shown a folder that is limited, so the stored place holds while one of its people is.
        connector._people_of_folder = AsyncMock(return_value=["carol@example.com"])
        connector._ask_for_parents = AsyncMock(side_effect=lambda _file, _drive, emails: shown if emails else _NoFolder.NOBODY)
        limited = MagicMock(id="rec-F", external_record_group_id="own-drive", parent_external_record_id=None)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda *_, external_record_id, **__: {"file-1": existing, "folder-F": limited}.get(external_record_id)
        )

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="own-drive", is_shared_drive=True
        )

        assert result.record.parent_external_record_id == folder
        assert result.record.inherit_permissions is bool(folder)
        assert connector.data_entities_processor.delete_permission_from_record.await_count == (1 if folder else 0)
        assert connector._ask_for_parents.await_args.args == ("file-1", "own-drive", ["carol@example.com"])

    async def test_a_limited_folder_whose_save_failed_is_queued_when_read_again(self, connector) -> None:
        """The failed read still stops its inheritance, so a replay must not depend on that edge."""
        state = self._store(connector)
        connector._sync_ledger = MagicMock()
        existing = MagicMock(id="rec-F", external_record_group_id="0APG", parent_external_record_id=None)
        dep = connector.data_entities_processor
        dep.get_record_by_external_id = AsyncMock(return_value=existing)
        inherits = {"rec-F"}
        dep.inheritance_when_unreadable = AsyncMock(side_effect=lambda _c, record_id, **_: record_id in inherits)
        dep.stop_inheriting_permissions = AsyncMock(side_effect=lambda record_id, _c: inherits.discard(record_id))
        connector._fetch_permissions = AsyncMock(return_value=([], True, []))
        metadata = _make_file_metadata(file_id="folder-F", mime_type="application/vnd.google-apps.folder",
                                       parents=["0APG"], owners=[])
        metadata["driveId"] = "0APG"
        metadata["inheritedPermissionsDisabled"] = True
        real_update = connector.drive_delta_sync_point.update_sync_point
        connector.drive_delta_sync_point.update_sync_point = AsyncMock(side_effect=RuntimeError("store down"))

        async def read() -> None:
            await connector._process_drive_item(
                metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="0APG", is_shared_drive=True
            )

        await read()
        connector._sync_ledger.fail_item.assert_called_once_with("folder-F")
        assert inherits == set() and "foreign_limited_subtrees" not in state
        connector.drive_delta_sync_point.update_sync_point = real_update
        await read()

        assert json.loads(state["foreign_limited_subtrees"]["folders"]) == [["0APG", "folder-F"]]

    async def test_a_run_that_stops_after_a_revocation_does_not_bring_the_leaver_back(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        connector._drop_leaver_grants = AsyncMock(side_effect=asyncio.CancelledError)
        with pytest.raises(asyncio.CancelledError):
            await connector._note_foreign_drives_reached(self._user("a@example.com"), [])
        self._next_run(connector)
        connector._drop_leaver_grants = AsyncMock()

        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])

        assert self._last_group_write(connector)[1] == ["b@example.com"]
        connector._drop_leaver_grants.assert_awaited_once()
        assert _drives(state)["0APG"]["members"] == ["b@example.com"]

    async def test_a_revocation_that_cannot_be_saved_is_not_written(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        connector.data_entities_processor.on_new_record_groups.reset_mock()
        connector.drive_delta_sync_point.update_sync_point = AsyncMock(side_effect=RuntimeError("store down"))

        with pytest.raises(RuntimeError):
            await connector._reconcile_foreign_drives("a@example.com", {})

        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()
        assert _drives(state)["0APG"]["members"] == ["a@example.com", "b@example.com"]

    async def test_a_member_who_joins_or_rejoins_reads_the_drive_from_the_start(self, connector) -> None:
        self._store(connector)
        connector.drive_delta_sync_point.delete_sync_point = AsyncMock()
        alice = self._user("a@example.com")

        await connector._note_foreign_drives_reached(alice, [self.FOREIGN])
        await connector._note_foreign_drives_reached(alice, [self.FOREIGN])
        assert connector.drive_delta_sync_point.delete_sync_point.await_count == 1
        await connector._note_foreign_drives_reached(alice, [])
        await connector._note_foreign_drives_reached(alice, [self.FOREIGN])

        assert connector.drive_delta_sync_point.delete_sync_point.await_count == 2
        key = connector.drive_delta_sync_point.delete_sync_point.await_args.args[0]
        assert key.endswith("a@example.com_0APG")

    async def test_a_join_whose_position_cannot_be_dropped_is_not_stored(self, connector) -> None:
        state = self._store(connector)
        connector.drive_delta_sync_point.delete_sync_point = AsyncMock(side_effect=RuntimeError("store down"))

        with pytest.raises(RuntimeError):
            await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])

        assert _drives(state) == {}

    async def test_members_read_a_drive_again_when_its_limited_folder_is_opened(self, connector) -> None:
        state = self._store(connector)
        connector.drive_delta_sync_point.delete_sync_point = AsyncMock()
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        connector.synced_users = [self._user("a@example.com"), self._user("z@example.com")]
        await connector._note_foreign_folder_limited("0APG", "folder-F", limited=True)
        assert await connector._note_foreign_folder_limited("0APG", "folder-F", limited=False) is False
        connector.drive_delta_sync_point.delete_sync_point.reset_mock()

        await connector._read_reopened_drives_again()
        await connector._read_reopened_drives_again()

        assert [c.args[0].rpartition("/")[2] for c in connector.drive_delta_sync_point.delete_sync_point.await_args_list] == [
            "a@example.com_0APG"
        ]
        assert json.loads(state["foreign_limited_subtrees"]["reopened"]) == []

    @pytest.mark.parametrize(
        ("drive", "stored_in", "shown", "inherits"),
        [("0APG", None, None, False), ("0APG", "0APG", None, True), ("own-drive", None, None, False),
         ("own-drive", "0OLD", None, False), ("own-drive", "own-drive", _NoFolder.NOT_SHOWN, False),
         ("own-drive", "own-drive", ["own-drive"], True)],
        ids=["foreign-new", "foreign-stored-at-the-root", "own-new", "own-moved-in", "own-stored-at-the-root-shown-to-nobody",
             "own-stored-at-the-root-shown-to-a-member"],
    )
    async def test_a_readable_item_with_a_hidden_unknown_folder_does_not_inherit(
        self, connector, drive, stored_in, shown, inherits
    ) -> None:
        """Hung off the drive's group it could skip a limited folder above it. A reader who is not a member is never
        shown the folder; the members of an own drive are, so one stored at the root is there only while one of them
        is shown it there."""
        self._store(connector)
        if drive == "own-drive":
            connector._who_is_shown_folders = AsyncMock(return_value=["amy@example.com"])
            connector._ask_for_parents = AsyncMock(return_value=shown)
        connector._is_drive_member = AsyncMock(return_value=False)
        batch = DrivePermissionBatch(
            [Permission(email="w@example.com", type=PermissionType.WRITE, entity_type=EntityType.USER)],
            saw_permission_details=True,
        )
        connector._fetch_permissions = AsyncMock(return_value=(batch, False, []))
        connector._drive_sharing_readers = AsyncMock(return_value=set())
        stored = stored_in and MagicMock(id="rec-1", external_record_group_id=stored_in, parent_external_record_id=None,
                                         parent_record_type=None, record_name="test.txt")
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stored)
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(
            side_effect=lambda _c, record_id, **_: record_id is not None
        )
        metadata = _make_file_metadata(parents=["x"], owners=[])
        del metadata["parents"]
        metadata["driveId"], metadata["capabilities"] = drive, {"canShare": True}
        connector.drive_data_source.files_get = AsyncMock(return_value=metadata)  # asked by id, Drive says the same

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="w@example.com", drive_id=drive, is_shared_drive=True
        )

        assert result.record.inherit_permissions is inherits
        assert connector._fetch_permissions.await_args.kwargs["keep_managers"] is not inherits

    @pytest.mark.parametrize("readable", [True, False], ids=["sharing-read", "sharing-not-read"])
    @pytest.mark.parametrize("drive", ["own-drive", "0APG"], ids=["own", "foreign"])
    @pytest.mark.parametrize(
        ("group", "parent", "stand_in", "member", "folder", "inherits"),
        [
            ("drive", None, True, False, None, False),
            ("drive", None, False, True, None, False),
            ("drive", "folder-F", False, True, None, False),
            ("drive", "folder-L", False, True, "folder-L", True),
            ("drive", "folder-F", False, False, "folder-F", True),
            (None, "my-folder", False, False, None, False),
        ],
        ids=["a-stand-in", "a-member-item-at-the-root", "a-member-item-in-an-open-folder", "a-member-item-below-a-limited-folder",
             "not-a-member", "stored-from-my-drive"],
    )
    async def test_with_its_folder_hidden_a_stored_item_keeps_its_place_only_when_the_reader_does_not_contradict_it(
        self, connector, group, parent, stand_in, member, folder, inherits, drive, readable
    ) -> None:
        """A member of the drive is shown every folder but those behind a limited one. Nobody of an own drive, nor of
        the limited folder, is shown any folder here: what is stored does not hold then."""
        self._store(connector)
        if drive == "own-drive":
            folder, inherits = None, False
        if member:
            await connector._note_foreign_drives_reached(self._user("viewer@example.com"), [self.FOREIGN])
        records = {
            "file-1": MagicMock(id="rec-1", external_record_group_id=drive if group else None, record_name="test.txt",
                                parent_external_record_id=parent, parent_record_type=parent and RecordType.FILE,
                                is_placeholder=stand_in),
            "folder-F": MagicMock(id="rec-F", external_record_group_id=drive, parent_external_record_id=None,
                                  is_placeholder=False),
            "folder-L": MagicMock(id="rec-L", external_record_group_id=drive, parent_external_record_id=None,
                                  is_placeholder=False),
            "my-folder": MagicMock(id="rec-M", external_record_group_id="bobs-drive", parent_external_record_id=None,
                                   is_placeholder=False),
        }
        metadata = self._viewer_item(connector, parents=["x"], records=records)
        del metadata["parents"]
        metadata["driveId"], metadata["capabilities"] = drive, {"canShare": readable}
        if readable:
            connector._fetch_permissions = AsyncMock(return_value=(
                DrivePermissionBatch(
                    [Permission(email="viewer@example.com", type=PermissionType.WRITE, entity_type=EntityType.USER)],
                    saw_permission_details=True,
                ), False, [],
            ))
        connector._drive_sharing_readers = AsyncMock(return_value=[])
        connector._permissions_as_drive_manager = AsyncMock(return_value=None)
        connector._is_drive_member = AsyncMock(return_value=member)
        connector._drive_role_of = AsyncMock(return_value=PermissionType.READ.value)
        connector._drop_grants_the_drive_keeps_out = AsyncMock()
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(
            side_effect=lambda _c, record_id, **_: record_id not in (None, "rec-L")
        )

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id=drive, is_shared_drive=True
        )

        assert result.record.parent_external_record_id == folder
        assert result.record.inherit_permissions is inherits
        looked_at = [c for c in connector.data_entities_processor.inheritance_when_unreadable.await_args_list
                     if c.args[1] in ("rec-F", "rec-L")]
        asked = member or drive == "own-drive"
        assert bool(looked_at) is (asked and parent in ("folder-F", "folder-L") and not stand_in)
        assert all(c.kwargs.get("written_back") is False for c in looked_at), "the folder is only looked at"

    @pytest.mark.parametrize("list_read", [False, True], ids=["own-grant-only", "whole-list-with-details"])
    @pytest.mark.parametrize("came_from", ["", "a shared drive", "the trash"])
    async def test_a_personal_item_keeps_its_folder_when_hidden_unless_it_came_from_elsewhere(
        self, connector, came_from, list_read
    ) -> None:
        item = MagicMock(id="rec-1", external_record_group_id=None, record_name="test.txt", is_placeholder=False,
                         parent_external_record_id="folder-F", parent_record_type=RecordType.FILE,
                         is_deleted=came_from == "the trash", delete_source=DeleteSource.CONNECTOR)
        metadata = self._own_drive_viewer(connector, item, inherits=came_from == "a shared drive")
        del metadata["driveId"]
        metadata["owners"] = [{"displayName": "Owner", "emailAddress": "owner@example.com", "permissionId": "p-own"}]
        connector._admin_sees_drive = AsyncMock(return_value=None)
        connector.drive_data_source.files_get = AsyncMock(return_value=dict(metadata))
        if list_read:
            connector._fetch_permissions = AsyncMock(return_value=(DrivePermissionBatch(
                [Permission(email="viewer@example.com", type=PermissionType.READ, entity_type=EntityType.USER)],
                saw_permission_details=True), False, []))

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="u1-root"
        )

        assert result.record.parent_external_record_id == (None if came_from else "folder-F")
        assert result.record.inherit_permissions is (list_read and not came_from)
        if came_from != "the trash":
            looked_at = connector.data_entities_processor.inheritance_when_unreadable.await_args_list[0]
            assert looked_at.kwargs == {"raise_on_error": True, "written_back": False}

    def _hidden_from_one(self, connector, shown: dict[str, list[str] | Exception]) -> tuple[dict, dict[str, AsyncMock]]:
        """An item whose folder is hidden from the reader, and the folder each other person is shown when asked now."""
        self._store(connector)
        connector.synced_users = [self._user(email) for email in shown]
        connector._drive_sharing_readers = AsyncMock(return_value=set())
        connector._who_is_shown_folders = AsyncMock(return_value=["amy@example.com"])
        reads = {}
        for email, folder in shown.items():
            reads[email] = AsyncMock(side_effect=folder) if isinstance(folder, Exception) else AsyncMock(
                return_value={"driveId": "own-drive", "parents": folder})
        connector._manager_sources = {email: MagicMock(files_get=read) for email, read in reads.items()}
        return {"id": "file-1", "driveId": "own-drive"}, reads

    @pytest.mark.parametrize(("amy", "bob", "folder", "bob_asked"), [
        ([], ["folder-F"], ["folder-F"], 1), ([], ["folder-G"], ["folder-G"], 1), ([], [], None, 1),
        (["folder-G"], [], ["folder-G"], 0), ([], _drive_403("domainPolicy"), None, 1),
        ([], _drive_403("userRateLimitExceeded"), "raises", 1),
        (_drive_403("userRateLimitExceeded"), ["folder-F"], ["folder-F"], 1),
        (_drive_403("userRateLimitExceeded"), [], "raises", 1),
    ], ids=["still there", "moved in their sight", "hidden from them now", "a member is shown it", "refused for good",
            "cannot be asked now", "a member cannot be asked", "a member cannot be asked, hidden from them now"])
    async def test_the_reader_who_was_shown_an_items_folder_is_asked_again_for_the_next_who_is_not(
        self, connector, amy, bob, folder, bob_asked,
    ) -> None:
        """What they were shown earlier in the run says where the item was. Carol is no member of the drive."""
        hidden, reads = self._hidden_from_one(connector, {"amy@example.com": amy, "bob@example.com": bob})
        connector._reads_as_drive_member = AsyncMock(return_value=False)
        await connector._parents_as_drive_manager({**hidden, "parents": ["folder-F"]}, "Bob@example.com")
        if folder == "raises":
            with pytest.raises(HttpError):
                await connector._parents_as_drive_manager(hidden, "carol@example.com")
            return
        for _ in range(2):
            assert await connector._parents_as_drive_manager(hidden, "carol@example.com") == folder
        assert reads["bob@example.com"].await_count == bob_asked
        reads["amy@example.com"].assert_awaited_once()

    @pytest.mark.parametrize(("member", "limited", "folder"), [
        (True, False, None), (True, True, ["folder-F"]), (False, False, ["folder-F"]),
    ], ids=["a member, open as stored", "a member, limited", "no member"])
    async def test_a_folder_one_reader_is_shown_and_a_member_is_not_counts_once_it_is_stored_as_limited(
        self, connector, member, limited, folder,
    ) -> None:
        hidden, _ = self._hidden_from_one(connector, {"amy@example.com": [], "bob@example.com": ["folder-F"]})
        state = connector.drive_delta_sync_point
        connector._reads_as_drive_member = AsyncMock(return_value=member)
        connector._limited_from = AsyncMock(return_value=MagicMock() if limited else None)
        failed = connector._track_failed_items()
        await connector._parents_as_drive_manager({**hidden, "parents": ["folder-F"]}, "bob@example.com")
        assert await connector._parents_as_drive_manager(hidden, "carol@example.com") == folder
        connector._limited_from.assert_awaited_with("folder-F") if member else None
        owed = json.loads((await state.read_sync_point("drive_places_owed") or {}).get("items", "{}"))
        assert (owed, failed) == (({}, set()) if folder else ({"file-1": ["own-drive", "bob@example.com"]}, {"file-1"}))

    @pytest.mark.parametrize(("member", "limited", "stored", "falls"), [
        (True, False, True, True), (False, False, True, False), (True, True, True, False), (True, False, False, False),
    ], ids=["a member, an open folder", "no member", "a limited folder", "not stored yet"])
    async def test_a_member_told_no_folder_takes_an_item_out_of_an_open_one_though_another_cannot_be_asked(
        self, connector, member, limited, stored, falls,
    ) -> None:
        """Until somebody answers, the item is read again by id, and as the people of that folder."""
        hidden, _ = self._hidden_from_one(connector, {"amy@example.com": _drive_403("userRateLimitExceeded")})
        connector._reads_as_drive_member = AsyncMock(return_value=member)
        connector._limited_from = AsyncMock(return_value=MagicMock() if limited else None)
        connector._people_of_folders_above = AsyncMock(return_value=["bob@example.com"])
        failed = connector._track_failed_items()

        async def asks() -> list[str] | None:
            return await connector._parents_as_drive_manager(
                hidden, "carol@example.com", MagicMock(parent_external_record_id="folder-F") if stored else None)

        if falls:
            assert await asks() is None and connector._manager_parents["file-1"] == ("own-drive", None, True, None)
            assert failed == {"file-1"} and not connector._sync_ledger.item_failures
        else:
            with pytest.raises(HttpError):
                await asks()
            assert not failed

    @pytest.mark.parametrize(("member", "shown", "limited", "filed", "placed", "left"), [
        (None, ["folder-F"], True, False, "bob@example.com", False),
        (None, ["folder-F"], False, False, None, True),
        (None, [], True, False, None, False),
        (None, ["folder-F"], True, True, None, False),
        (None, _drive_403("userRateLimitExceeded"), True, False, None, True),
        (None, _drive_403("domainPolicy"), True, False, None, True),
        (["folder-F"], [], False, False, "amy@example.com", False),
        ([], ["folder-F"], False, False, None, True),
        (_drive_403("userRateLimitExceeded"), ["folder-F"], True, False, "bob@example.com", False),
        (_drive_403("userRateLimitExceeded"), [], True, False, None, True),
    ], ids=[
        "limited now", "open still", "not shown it", "filed meanwhile", "cannot be asked now", "refused",
        "a member is shown an open one", "a member is not, open still", "a member cannot be asked, limited now",
        "a member cannot be asked, the other is not shown it",
    ])
    async def test_an_owed_item_is_filed_as_a_member_who_is_shown_it_or_as_another_once_its_folder_is_stored_as_limited(
        self, connector, member, shown, limited, filed, placed, left,
    ) -> None:
        self._hidden_from_one(connector, {"bob@example.com": shown, **({} if member is None else {"amy@example.com": member})})
        connector._who_is_shown_folders = AsyncMock(return_value=[] if member is None else ["amy@example.com"])
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=MagicMock(external_record_group_id="own-drive"))
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=filed)
        connector._limited_from = AsyncMock(return_value=MagicMock() if limited else None)
        connector._place_as_manager = AsyncMock(return_value=True)
        await connector._owe_place("file-1", "own-drive", ["bob@example.com"])
        await connector._place_owed_items()
        assert [c.args[2] for c in connector._place_as_manager.await_args_list] == ([placed] if placed else [])
        owed = json.loads((await connector.drive_delta_sync_point.read_sync_point("drive_places_owed"))["items"])
        assert owed == ({"file-1": ["own-drive", "bob@example.com"]} if left else {})

    async def test_an_owed_item_nobody_can_be_asked_about_waits_until_somebody_can(self, connector) -> None:
        self._hidden_from_one(connector, {"amy@example.com": ["folder-F"]})
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=MagicMock(external_record_group_id="own-drive"))
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=False)
        connector._place_as_manager = AsyncMock(return_value=True)
        connector._who_is_shown_folders = AsyncMock(return_value=[])  # a member group is not listed, and Bob is not synced
        await connector._owe_place("file-1", "own-drive", ["bob@example.com"])
        for _ in range(2):
            await connector._place_owed_items()
        connector._place_as_manager.assert_not_awaited()
        connector._who_is_shown_folders = AsyncMock(return_value=["amy@example.com"])
        await connector._place_owed_items()
        connector._place_as_manager.assert_awaited_once()

    @pytest.mark.parametrize(("listed", "admin_sees", "members", "stays"), [
        (True, None, set(), False), (False, None, set(), True), (False, True, set(), True),
        (False, False, {"eve@example.com"}, True), (False, False, set(), False),
    ], ids=["none of its people are here", "not known", "left out by the listing", "its members are not synced now", "gone"])
    async def test_an_owed_item_waits_while_who_is_in_its_drive_is_not_known(
        self, connector, listed, admin_sees, members, stays,
    ) -> None:
        """Bob, of its old folder, is not shown it. That settles it only where nobody else could still be asked."""
        self._hidden_from_one(connector, {"bob@example.com": []})
        connector._listed_shared_drive_ids = {"own-drive"} if listed else set()
        connector._admin_sees_drive = AsyncMock(return_value=admin_sees)
        connector._foreign_drive_members = AsyncMock(return_value=members)
        connector._who_is_shown_folders = AsyncMock(return_value=[])
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=MagicMock(external_record_group_id="own-drive"))
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=False)
        assert await connector._place_owed_item("file-1", "own-drive", ["bob@example.com"]) is not stays

    @pytest.mark.parametrize(("folder", "item", "unread", "does", "stays"), [
        ("selected", "a file", None, "files", False), ("selected", "a file in our trash", None, "files", False),
        ("limited", "a file", None, "files", False), ("limited", "a file in our trash", None, "files", False),
        ("limited", "a folder", None, "files", False),
        ("limited", "a file", "limited", None, True), ("limited", "a folder", "limited", None, True),
        ("limited", "a file in our trash", "limited", None, True),
        ("elsewhere", "a file", None, "removes", False), ("elsewhere", "a folder", None, "removes all", False),
        ("elsewhere", "a file in our trash", None, None, False), ("own-drive", "a file", None, "removes", False),
        ("elsewhere", "a file", "elsewhere", None, True), ("elsewhere", "a folder", "elsewhere", None, True),
        ("elsewhere", "a file", "a selected folder", None, True),
        ("elsewhere", "a file in our trash", "a selected folder", None, True),
        ("elsewhere", "a folder", "a selected folder nobody is shown", None, True),
        ("elsewhere", "a folder above the selected one", None, "files", False),
    ])
    async def test_an_owed_item_is_filed_in_the_selected_folders_alone(
        self, connector, folder, item, unread, does, stays,
    ) -> None:
        """A feed that names its new folder does not remove it: it is stored in no folder, so it does not seem to leave one.
        Nobody listed the limited folder in this run, and it lies in the selected one."""
        self._hidden_from_one(connector, {"amy@example.com": [folder]})
        above, reads = {"limited": "selected", "elsewhere": "own-drive", "file-1": folder}, []

        async def read(**kw: object) -> dict:
            reads.append(kw["fileId"])
            if kw["fileId"] == unread:
                raise _drive_403("userRateLimitExceeded")
            return {"driveId": "own-drive", "parents": [above[kw["fileId"]]]}

        connector._manager_sources["amy@example.com"].files_get = read
        is_dir, trashed = "folder" in item, "trash" in item
        record = MagicMock(
            id="r1", external_record_id="file-1", external_record_group_id="own-drive", parent_external_record_id=None,
            mime_type="text/directory" if is_dir else "text/plain", is_deleted=trashed,
            delete_source=DeleteSource.CONNECTOR if trashed else None,
        )
        seed = MagicMock(external_record_id="selected", parent_external_record_id="file-1" if "above" in item else "own-drive")
        records = {"file-1": record, "selected": seed}
        entities = connector.data_entities_processor = AsyncMock()
        entities.get_record_by_external_id = AsyncMock(side_effect=lambda **kw: records.get(kw["external_record_id"]))
        entities.inheritance_when_unreadable = AsyncMock(return_value=False)
        entities.on_records_deleted_cascade = AsyncMock(return_value={})
        connector._folder_seed_ids, connector._tracked_folder_ids = {"selected"}, {"selected"}
        # A selected shortcut whose owner could not read it now: its target is not known, the others are not shown it.
        connector._folders_probed = {"selected"} if unread == "a selected folder nobody is shown" else set()
        connector._expanded_folder_ids = set() if (unread or "").startswith("a selected folder") else {"selected"}
        update = connector._process_drive_item = AsyncMock(return_value=MagicMock())
        connector._handle_record_updates = AsyncMock()
        connector._copies_no_source_access = AsyncMock(return_value=False)
        await connector._owe_place("file-1", "own-drive", [])
        await connector._place_owed_items()
        assert reads.count("file-1") == 2  # where it is, and what is stored of it
        done = {"files": update, "removes": entities.on_record_deleted, "removes all": entities.on_records_deleted_cascade}
        assert [name for name, write in done.items() if write.await_count] == ([does] if does else [])
        owed = json.loads((await connector.drive_delta_sync_point.read_sync_point("drive_places_owed"))["items"])
        assert owed == ({"file-1": ["own-drive"]} if stays else {})

    async def test_the_folders_above_the_owed_items_are_read_once_a_run(self, connector) -> None:
        connector._folder_seed_ids, connector._tracked_folder_ids = {"selected"}, {"selected"}
        source = MagicMock(files_get=AsyncMock(side_effect=lambda **kw: {
            "driveId": "own-drive", "parents": [{"deep": "limited", "limited": "selected"}[kw["fileId"]]]}))
        for _ in range(3):
            assert await connector._is_below_a_selected_folder("deep", "own-drive", source) is True
        assert source.files_get.await_count == 2

    async def test_an_item_listed_while_the_owed_ones_are_read_stays_on_the_list(self, connector) -> None:
        self._hidden_from_one(connector, {"amy@example.com": ["folder-F"]})

        async def lists_others(file_id: str, *_: object) -> bool:
            await connector._owe_place("file-2", "own-drive", [])
            await connector._owe_place("file-1", "own-drive", ["bob@example.com"])  # anew, with somebody else to ask
            return True

        connector._place_owed_item = AsyncMock(side_effect=lists_others)
        for file_id in ("file-0", "file-1"):
            await connector._owe_place(file_id, "own-drive", [])
        await connector._place_owed_items()
        owed = json.loads((await connector.drive_delta_sync_point.read_sync_point("drive_places_owed"))["items"])
        assert owed == {"file-1": ["own-drive", "bob@example.com"], "file-2": ["own-drive"]}

    @pytest.mark.parametrize("ends", ["before", "meanwhile"])
    async def test_an_item_to_file_stays_listed_while_no_access_is_written(self, connector, ends) -> None:
        self._hidden_from_one(connector, {"amy@example.com": ["folder-F"]})
        await connector._owe_place("file-1", "own-drive", [])
        connector._place_owed_item = AsyncMock(return_value=True)
        connector._copies_no_source_access = AsyncMock(side_effect=[ends == "before", True])
        await connector._place_owed_items()
        assert connector._place_owed_item.await_count == (ends == "meanwhile")
        connector._copies_no_source_access = AsyncMock(return_value=False)
        await connector._place_owed_items()
        assert json.loads((await connector.drive_delta_sync_point.read_sync_point("drive_places_owed"))["items"]) == {}
        assert connector._place_owed_item.await_count == 1 + (ends == "meanwhile")

    async def test_past_the_cap_the_drive_of_owed_items_is_listed_again_in_full(self, connector) -> None:
        """Ten thousand items cost no more than the cap: one small write each up to it, and none after it."""
        self._hidden_from_one(connector, {"amy@example.com": ["folder-F"], "bob@example.com": ["folder-F"]})
        connector._place_owed_item = AsyncMock(return_value=True)
        connector._read_drive_again = AsyncMock()
        points = connector.drive_delta_sync_point
        written, update, failed = [], points.update_sync_point, connector._track_failed_items()

        async def counted(key: str, data: dict) -> object:
            if key == "drive_places_owed":
                written.append(len(json.dumps(data)))
            return await update(key, data)

        points.update_sync_point = counted
        await connector._owe_place("of-another", "other-drive", [])
        for n in range(10_000):
            await connector._owe_place(f"file-{n}", "own-drive", ["bob@example.com"])
        assert len(written) == MAX_FAILED_ITEMS + 1 and max(written) < 100 * MAX_FAILED_ITEMS
        assert len(failed) == MAX_FAILED_ITEMS  # those past the cap do not make the reader's own checkpoint go
        connector._places_owed = None  # the run ends here; the next one reads the list again
        await connector._place_owed_items()
        assert [c.args[0] for c in connector._place_owed_item.await_args_list] == ["of-another"]
        connector._read_drive_again.assert_awaited_once_with("own-drive", reseed=False)
        assert (await points.read_sync_point("drive_places_owed")) == {"items": "{}", "whole": "[]"}

    async def test_a_folder_shown_after_the_others_were_asked_is_asked_for_again_unless_it_is_the_same(self, connector) -> None:
        hidden, reads = self._hidden_from_one(connector, {"amy@example.com": ["folder-F"], "bob@example.com": ["folder-G"]})
        assert await connector._parents_as_drive_manager(hidden, "carol@example.com") == ["folder-F"]
        await connector._parents_as_drive_manager({**hidden, "parents": ["folder-F"]}, "bob@example.com")
        assert await connector._parents_as_drive_manager(hidden, "carol@example.com") == ["folder-F"]
        reads["amy@example.com"].assert_awaited_once()
        reads["amy@example.com"].return_value = {"driveId": "own-drive", "parents": ["folder-G"]}
        await connector._parents_as_drive_manager({**hidden, "parents": ["folder-H"]}, "bob@example.com")
        assert await connector._parents_as_drive_manager(hidden, "carol@example.com") == ["folder-G"]
        assert reads["amy@example.com"].await_count == 2
        reads["bob@example.com"].assert_not_awaited()

    @pytest.mark.parametrize("members", [("amy@example.com", "bob@example.com"), ("bob@example.com",)], ids=["a Manager", "a member"])
    async def test_a_reader_shown_a_folder_while_others_are_asked_has_them_asked_again(self, connector, members) -> None:
        """The answer that was on its way is not taken, nor what that reader was shown: it is asked for once more."""
        hidden, reads = self._hidden_from_one(connector, dict.fromkeys(members, ["folder-F"]))
        connector._who_is_shown_folders = AsyncMock(return_value=[members[0]])
        asked, first = reads[members[0]], {"driveId": "own-drive", "parents": ["folder-F"]}

        async def moved_meanwhile(**_: object) -> dict:
            asked.side_effect = None
            asked.return_value = {"driveId": "own-drive", "parents": ["folder-G"]}
            await connector._parents_as_drive_manager({**hidden, "parents": ["folder-F"]}, "bob@example.com")
            return first

        asked.side_effect = moved_meanwhile
        for _ in range(2):
            assert await connector._parents_as_drive_manager(hidden, "carol@example.com") == ["folder-G"]
        assert asked.await_count == 2
        await connector._parents_as_drive_manager({"id": "file-1", "parents": ["my-folder"]}, "amy@example.com")
        asked.return_value = {"driveId": "own-drive"}
        assert await connector._parents_as_drive_manager(hidden, "carol@example.com") is None, "it left the drive in between"

    async def test_an_item_shown_to_others_whenever_somebody_is_asked_is_filed_nowhere(self, connector) -> None:
        hidden, reads = self._hidden_from_one(connector, {"amy@example.com": ["folder-F"]})

        async def shown_again(**_: object) -> dict:
            await connector._parents_as_drive_manager({**hidden, "parents": ["folder-G"]}, "bob@example.com")
            return {"driveId": "own-drive", "parents": ["folder-F"]}

        reads["amy@example.com"].side_effect = shown_again
        assert await connector._parents_as_drive_manager(hidden, "carol@example.com") is None
        assert reads["amy@example.com"].await_count == 3

    @pytest.mark.parametrize("limited", [False, True], ids=["an open folder", "a limited folder"])
    @pytest.mark.parametrize(("answer", "holds"), [
        (["folder-F"], True), (["folder-G"], False), (_NoFolder.NOT_SHOWN, False), (_NoFolder.REFUSED, True),
        (_NoFolder.NOBODY, None),
    ], ids=["shown it there", "shown it elsewhere", "not shown it", "refused too", "nobody"])
    async def test_where_the_drives_members_are_refused_the_people_of_the_stored_folder_tell_whether_it_holds(
        self, connector, limited, answer, holds,
    ) -> None:
        """The reader is no member. With nobody to ask, a file below a limited folder is filed nowhere."""
        self._store(connector)
        folder = MagicMock(id="rec-F", parent_external_record_id="folder-E", is_placeholder=False)
        above = MagicMock(id="rec-E", parent_external_record_id=None, is_placeholder=False)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda *_, external_record_id, **__: {"folder-F": folder, "folder-E": above}[external_record_id])
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(
            side_effect=lambda _c, record_id, **_: not (limited and record_id == "rec-F"))
        connector._people_of_folder = AsyncMock(side_effect=lambda f: {"rec-F": ["bob@x.com"], "rec-E": ["bob@x.com", "eve@x.com"]}[f.id])
        connector._reads_as_drive_member = AsyncMock(return_value=False)
        connector._manager_parents = {"file-1": ("own-drive", None, False, None)}
        connector._ask_for_parents = AsyncMock(return_value=answer)
        stored = MagicMock(id="rec-1", external_record_group_id="own-drive", parent_external_record_id="folder-F",
                           is_placeholder=False, is_deleted=False)

        unknown = await connector._folder_is_unknown({"id": "file-1", "driveId": "own-drive"}, stored, "carol@x.com")

        assert unknown is not (not limited if holds is None else holds)
        connector._ask_for_parents.assert_awaited_once_with(
            "file-1", "own-drive", ["bob@x.com"] if limited else ["bob@x.com", "eve@x.com"])

    async def test_an_own_drives_item_read_by_one_who_is_no_member_stays_where_a_member_is_shown_it(self, connector) -> None:
        item = MagicMock(id="rec-1", external_record_group_id="own-drive", record_name="test.txt", is_placeholder=False,
                         parent_external_record_id="folder-F", parent_record_type=RecordType.FILE)
        metadata = self._own_drive_viewer(connector, item, inherits=True)
        connector._is_drive_member = AsyncMock(return_value=False)
        connector._who_is_shown_folders = AsyncMock(return_value=["amy@example.com"])
        connector._ask_for_parents = AsyncMock(return_value=["folder-F"])

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="own-drive", is_shared_drive=True
        )

        assert result.record.parent_external_record_id == "folder-F"
        assert result.record.inherit_permissions is True
        connector._ask_for_parents.assert_awaited_once_with("file-1", "own-drive", ["amy@example.com"])

    def _shown_to_another(self, connector, stored: str, *, members: list[str], unread: bool = False) -> dict:
        """A reader who is not told the item's folder, after another one was shown it in folder-F."""
        item = None if stored == "nothing" else MagicMock(
            id="rec-1", external_record_group_id="own-drive", record_name="test.txt", is_placeholder=stored == "a stand-in",
            parent_external_record_id=None if stored == "a stand-in" else "folder-F", parent_record_type=RecordType.FILE)
        metadata = self._own_drive_viewer(connector, item, inherits=True)
        connector._drive_member_email_list = AsyncMock(return_value=members)
        connector._drive_members_unread = {"own-drive"} if unread else set()
        connector._is_drive_member = type(connector)._is_drive_member.__get__(connector)
        connector._manager_parents = {"file-1": ("own-drive", ["folder-F"], False, "amy@example.com")}
        connector._who_is_shown_folders = AsyncMock(return_value=[])
        connector.synced_users = [self._user("amy@example.com")]
        connector._manager_sources = {"amy@example.com": MagicMock(files_get=AsyncMock(
            return_value={"driveId": "own-drive", "parents": ["folder-F"]}))}
        return metadata

    @pytest.mark.parametrize("stored", ["nothing", "a stand-in"])
    @pytest.mark.parametrize("member", [True, False], ids=["a listed member", "a member group is not listed"])
    async def test_a_new_item_shown_to_another_reader_is_stored_there_unless_a_member_is_not_told_an_open_folder(
        self, connector, stored, member,
    ) -> None:
        """A member is told every folder but those behind a limited one. Told none, and with the folder stored as open,
        nothing is inherited from it, as before; the item is read again as the one who was shown it."""
        metadata = self._shown_to_another(
            connector, stored, members=["viewer@example.com"] if member else [], unread=not member)
        connector._owe_place = AsyncMock()

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="own-drive", is_shared_drive=True
        )

        assert (result.record.parent_external_record_id, result.record.inherit_permissions) == (
            (None, False) if member else ("folder-F", True))
        assert connector._owe_place.await_args_list == (
            [call("file-1", "own-drive", ["amy@example.com"])] if member else [])
        assert [p.email for p in result.new_permissions] == ["viewer@example.com"]
        connector.data_entities_processor.delete_permission_from_record.assert_not_awaited()

    async def test_a_stored_item_leaves_an_open_folder_a_member_is_not_told_and_they_keep_their_own_grant(self, connector) -> None:
        """As before, though another reader is shown it there: it is read again as them."""
        metadata = self._shown_to_another(connector, "the file", members=["viewer@example.com"])
        connector._limited_folder_above = AsyncMock(return_value=None)
        connector._owe_place = AsyncMock()

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="own-drive", is_shared_drive=True
        )

        assert (result.record.parent_external_record_id, result.record.inherit_permissions) == (None, False)
        connector._owe_place.assert_awaited_once_with("file-1", "own-drive", ["amy@example.com"])
        connector.data_entities_processor.delete_permission_from_record.assert_not_awaited()

    @pytest.mark.parametrize("limited", [False, True], ids=["in an open folder", "below a limited one"])
    async def test_a_members_answer_settles_only_an_open_place_while_a_member_group_is_not_listed(self, connector, limited) -> None:
        """A limited folder may name only people of that group: nothing is written there until it is listed."""
        metadata = self._shown_to_another(connector, "the file", members=[], unread=True)
        connector._manager_parents = {}
        connector._limited_folder_above = AsyncMock(return_value=MagicMock(id="rec-F") if limited else None)
        connector._who_is_shown_folders = AsyncMock(return_value=["amy@example.com"])
        connector._ask_for_parents = AsyncMock(return_value=_NoFolder.NOT_SHOWN)

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="own-drive", is_shared_drive=True
        )

        if limited:
            assert result is None
        else:
            assert (result.record.parent_external_record_id, result.record.inherit_permissions) == (None, False)

    async def test_a_stored_file_is_kept_while_a_member_group_is_not_listed(self, connector) -> None:
        metadata = self._shown_to_another(connector, "the file", members=[], unread=True)
        assert await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="own-drive", is_shared_drive=True
        ) is None

    @pytest.mark.parametrize(("refused", "clears"), [
        (lambda: _drive_403("domainPolicy"), False),
        (lambda: RefreshError("unauthorized_client: refused", {"error": "unauthorized_client"}), False),
        (lambda: _drive_403("userRateLimitExceeded"), True),
        (lambda: RefreshError("invalid_grant: Invalid JWT Signature.", {"error": "invalid_grant",
                                                                       "error_description": "Invalid JWT Signature."}), True),
    ], ids=["the domain's policy", "their sign-in", "a rate limit", "a key that is not accepted"])
    async def test_one_whom_google_refuses_for_good_is_not_asked_for_a_folder_again(self, connector, refused, clears) -> None:
        """The next one is asked. One who reads the drive's sharing, or a failure that may clear, holds the item."""
        self._store(connector)
        connector.synced_users = [self._user("amy@example.com"), self._user("ben@example.com")]
        connector._drive_sharing_readers = AsyncMock(return_value=[])
        amy = MagicMock(files_get=AsyncMock(side_effect=refused()))
        ben = MagicMock(files_get=AsyncMock(return_value={"driveId": "own-drive"}))
        connector._manager_sources = {"amy@example.com": amy, "ben@example.com": ben}
        people = ["amy@example.com", "ben@example.com"]

        if clears:
            with pytest.raises(Exception):  # noqa: B017 - Google's own error
                await connector._ask_for_parents("file-1", "own-drive", people)
            return
        for _ in range(2):
            assert await connector._ask_for_parents("file-1", "own-drive", people) is _NoFolder.NOT_SHOWN
        amy.files_get.assert_awaited_once()

        assert await connector._ask_for_parents("file-1", "own-drive", people[:1]) is _NoFolder.REFUSED
        assert await connector._ask_for_parents("file-1", "own-drive", []) is _NoFolder.NOBODY

        connector._drive_sharing_readers = AsyncMock(return_value=people)
        with pytest.raises(Exception):  # noqa: B017 - Google's own error
            await connector._ask_for_parents("file-1", "own-drive", people)

    @pytest.mark.parametrize("order", [("file-F", "file-L"), ("file-L", "file-F")], ids=["open-folder-first", "limited-folder-first"])
    async def test_files_read_after_everyone_was_refused_for_good_keep_their_place_as_the_first_did(self, connector, order) -> None:
        """Those refused at the first file are not asked at the second. That is still a refusal, not a drive with nobody
        to ask, so what a file keeps does not depend on which was read first."""
        records = {
            f"file-{f}": MagicMock(id=f"rec-file-{f}", external_record_group_id="own-drive", parent_record_type=RecordType.FILE,
                                   parent_external_record_id=f"folder-{f}", record_name="test.txt", is_placeholder=False)
            for f in "FL"
        } | {
            f"folder-{f}": MagicMock(id=f"rec-{f}", external_record_group_id="own-drive", parent_external_record_id=None,
                                     is_placeholder=False)
            for f in "FL"
        }
        metadata = self._own_drive_viewer(connector, records["file-F"], inherits=True)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda *_, external_record_id, **__: records.get(external_record_id)
        )
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(
            side_effect=lambda _c, record_id, **_: record_id != "rec-L"
        )
        connector._is_drive_member = AsyncMock(return_value=False)  # the reader is no member
        people = ["amy@example.com", "ben@example.com"]
        connector.synced_users = [self._user(email) for email in people]
        connector._drive_member_email_list = AsyncMock(return_value=people)
        connector._people_of_folder = AsyncMock(return_value=people)
        connector._drive_sharing_readers = AsyncMock(return_value=[])
        connector._manager_sources = {
            email: MagicMock(files_get=AsyncMock(side_effect=_drive_403("domainPolicy"))) for email in people
        }

        for file_id in order:
            result = await connector._process_drive_item(
                metadata={**metadata, "id": file_id}, user_id="u1", user_email="viewer@example.com", drive_id="own-drive",
                is_shared_drive=True,
            )
            assert (result.record.parent_external_record_id, result.record.inherit_permissions) == (
                file_id.replace("file", "folder"), True), file_id

        for source in connector._manager_sources.values():
            source.files_get.assert_awaited_once()

    @pytest.mark.parametrize(("shown", "folder"), [(["folder-L"], "folder-L"), (["own-drive"], None)], ids=["moved", "root"])
    async def test_a_hidden_folder_is_asked_of_a_manager_once_and_the_item_is_placed_there(self, connector, shown, folder) -> None:
        stored = MagicMock(id="rec-1", external_record_group_id="own-drive", parent_external_record_id="folder-F",
                           parent_record_type=RecordType.FILE, record_name="test.txt", is_placeholder=False)
        metadata = self._own_drive_viewer(connector, stored, inherits=True)
        connector.synced_users = [self._user("content@example.com"), self._user("manager@example.com")]
        connector._drive_sharing_readers = AsyncMock(return_value=["content@example.com", "manager@example.com"])
        cut_out = MagicMock(files_get=AsyncMock(return_value={"driveId": "own-drive"}))
        manager = MagicMock(files_get=AsyncMock(return_value={"driveId": "own-drive", "parents": shown}))
        connector._manager_sources = {"content@example.com": cut_out, "manager@example.com": manager}

        for _ in range(2):
            result = await connector._process_drive_item(
                metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="own-drive", is_shared_drive=True
            )
            assert result.record.parent_external_record_id == folder
            assert result.record.inherit_permissions is True

        cut_out.files_get.assert_awaited_once()
        manager.files_get.assert_awaited_once()

    ROOT_MARKER = "root_items_checked"

    def _root_check(self, connector, ids: list[str], *, listed: object, get: object = None) -> tuple[dict, MagicMock]:
        """Stored items of own-drive without a folder, and a Manager who lists its root and reads each item."""
        state = self._store(connector)
        connector._shared_drives_listed, connector._synced_drive_ids = True, {"own-drive"}
        connector.synced_users = [self._user("manager@example.com")]
        connector._drive_members_by_role = AsyncMock(return_value=(["manager@example.com"], []))
        connector._process_drive_item = AsyncMock(
            side_effect=lambda metadata, *_a, **_k: MagicMock(item=metadata["id"], is_new=False)
        )
        connector._handle_record_updates = AsyncMock()
        records = [MagicMock(id=f"rec-{i}", external_record_id=i, parent_external_record_id=None) for i in ids]
        records.append(MagicMock(id="rec-in", external_record_id="in", parent_external_record_id="folder-F"))
        dep = connector.data_entities_processor
        dep.get_record_group_by_external_id = AsyncMock(return_value=MagicMock(id="group-1"))
        dep.get_records_by_status = AsyncMock(return_value=records)
        dep.stop_inheriting_permissions = AsyncMock()
        dep._access_changed = AsyncMock()
        source = MagicMock(
            files_list=AsyncMock(side_effect=listed),
            files_get=AsyncMock(side_effect=get or (
                lambda fileId, **_: {"id": fileId, "driveId": "own-drive", "parents": ["folder-L"]}
            )),
        )
        connector._manager_sources = {"manager@example.com": source}
        return state, source

    @staticmethod
    def _stopped(connector) -> list[str]:
        return [c.args[0] for c in connector.data_entities_processor.stop_inheriting_permissions.await_args_list]

    @staticmethod
    def _written(connector) -> list[str]:
        return [c.args[0].item for c in connector._handle_record_updates.await_args_list]

    async def test_stored_root_items_the_root_does_not_have_stop_inheriting_and_are_placed_once(self, connector) -> None:
        state, source = self._root_check(connector, ["b", "a", "kept"], listed=[
            {"files": [{"id": "x"}], "nextPageToken": "2"}, {"files": [{"id": "kept"}]},
        ])
        order = MagicMock()
        order.attach_mock(connector.data_entities_processor.stop_inheriting_permissions, "stop")
        order.attach_mock(connector._handle_record_updates, "write")

        await connector._check_stored_root_items_once()

        assert self._stopped(connector) == ["rec-a", "rec-b"]
        assert self._written(connector) == ["a", "b"]
        assert [c[0] for c in order.mock_calls] == ["stop", "stop", "write", "write"]
        assert json.loads(state[self.ROOT_MARKER]["drives"]) == ["own-drive"]
        await connector._check_stored_root_items_once()
        assert source.files_list.await_count == 2

    @pytest.mark.parametrize("listed", [
        [{"files": [{"id": "x"}], "nextPageToken": "2"}, RuntimeError("Google did not answer")],
        [{"files": [{"id": "x"}], "incompleteSearch": True}],
        [{"files": [], "nextPageToken": "2"}, {"files": [], "nextPageToken": "2"}],
        [{}],
    ], ids=["failed", "incomplete", "repeated-page", "no-list"])
    async def test_a_root_not_listed_in_full_changes_nothing_and_is_listed_again(self, connector, listed) -> None:
        state, _ = self._root_check(connector, ["a"], listed=listed)

        await connector._check_stored_root_items_once()

        assert self._stopped(connector) == [] and self._written(connector) == []
        assert self.ROOT_MARKER not in state

    async def test_a_root_check_stopped_partway_goes_on_after_the_last_item(self, connector, monkeypatch) -> None:
        monkeypatch.setattr("app.ee.permission_sync.google_drive_workspace.ROOT_ITEMS_MAX_CHECKS", 2)
        state, _ = self._root_check(connector, ["a", "b", "c"], listed=lambda **_: {"files": []})

        await connector._check_stored_root_items_once()

        assert self._stopped(connector) == ["rec-a", "rec-b", "rec-c"]
        assert self._written(connector) == ["a", "b"]
        assert json.loads(state[self.ROOT_MARKER]["drives"]) == []
        await connector._check_stored_root_items_once()
        assert self._written(connector) == ["a", "b", "c"]
        assert json.loads(state[self.ROOT_MARKER]["drives"]) == ["own-drive"]

    async def test_an_item_whose_read_fails_inherits_nothing_and_its_drive_is_compared_again(self, connector) -> None:
        answers = [RuntimeError("Google did not answer"), {"id": "a", "driveId": "own-drive", "parents": ["folder-L"]}]
        state, _ = self._root_check(connector, ["a"], listed=lambda **_: {"files": []}, get=answers)

        await connector._check_stored_root_items_once()

        assert self._stopped(connector) == ["rec-a"] and self._written(connector) == []
        assert json.loads(state[self.ROOT_MARKER]["drives"]) == []
        await connector._check_stored_root_items_once()
        assert self._written(connector) == ["a"]
        assert json.loads(state[self.ROOT_MARKER]["drives"]) == ["own-drive"]

    @pytest.mark.parametrize("ids", [["a", "b"], []], ids=["misplaced", "none"])
    async def test_the_cached_lists_are_dropped_once_per_drive_with_misplaced_items(self, connector, ids) -> None:
        """An earlier run may have stopped between a stored write and its drop; the write itself finds nothing then."""
        self._root_check(connector, ids, listed=lambda **_: {"files": []})
        order = MagicMock()
        order.attach_mock(connector.data_entities_processor.stop_inheriting_permissions, "stop")
        order.attach_mock(connector.data_entities_processor._access_changed, "drop")
        order.attach_mock(connector._handle_record_updates, "write")

        await connector._check_stored_root_items_once()

        assert [c[0] for c in order.mock_calls] == (["stop", "stop", "drop", "write", "write"] if ids else [])

    async def test_the_next_manager_lists_the_root_when_the_first_cannot(self, connector) -> None:
        state, second = self._root_check(connector, ["a", "kept"], listed=lambda **_: {"files": [{"id": "kept"}]})
        first = MagicMock(files_list=AsyncMock(side_effect=self._google_says(500)), files_get=AsyncMock())
        connector.synced_users = [self._user("first@example.com"), self._user("manager@example.com")]
        connector._drive_members_by_role = AsyncMock(return_value=(["first@example.com", "manager@example.com"], []))
        connector._manager_sources["first@example.com"] = first

        await connector._check_stored_root_items_once()

        assert self._stopped(connector) == ["rec-a"] and self._written(connector) == ["a"]
        first.files_get.assert_not_awaited()
        assert second.files_get.await_count == 1
        assert json.loads(state[self.ROOT_MARKER]["drives"]) == ["own-drive"]

    @pytest.mark.parametrize("reason", ["no-manager", "source-access-not-copied"])
    async def test_a_root_nobody_can_list_is_left_for_a_later_run(self, connector, reason) -> None:
        state, source = self._root_check(connector, ["a"], listed=lambda **_: {"files": []})
        if reason == "no-manager":
            connector._drive_members_by_role = AsyncMock(return_value=([], ["content@example.com"]))
        else:
            connector._copies_no_source_access = AsyncMock(return_value=True)

        await connector._check_stored_root_items_once()

        source.files_list.assert_not_awaited()
        assert self._stopped(connector) == [] and self.ROOT_MARKER not in state

    @staticmethod
    def _google_says(status: int, reason: str = "x") -> object:
        from googleapiclient.errors import HttpError

        content = json.dumps({"error": {"code": status, "errors": [{"reason": reason}]}}).encode()
        return HttpError(MagicMock(status=status, reason="x"), content)

    def _reported_removed(self, connector, *, parent: str | None, file: object, place: object, drive: str = "own-drive") -> tuple:
        """A stored item one member's feed reports removed, and what Google answers that member."""
        self._store(connector)
        stored = MagicMock(id="rec-1", external_record_id="file-1", external_record_group_id=drive, connector_id="conn-1",
                           parent_external_record_id=parent)
        dep = connector.data_entities_processor
        dep.get_record_by_external_id = AsyncMock(return_value=stored)
        inherits = {"rec-1"}
        dep.inheritance_when_unreadable = AsyncMock(side_effect=lambda _c, record_id, **_: record_id in inherits)
        dep._access_changed = AsyncMock()

        def forget(record: MagicMock) -> bool:
            record.parent_external_record_id = None
            inherits.discard(record.id)
            return True

        dep.forget_record_place = AsyncMock(side_effect=forget)
        dep.delete_permission_from_record = AsyncMock()

        def answer(what: object) -> dict:
            if isinstance(what, Exception):
                raise what
            return what

        source = MagicMock(
            files_get=AsyncMock(side_effect=lambda fileId, **_: answer(file if fileId == "file-1" else place)),
            drives_get=AsyncMock(side_effect=lambda **_: answer(place)),
        )
        return stored, source

    @pytest.mark.parametrize("parent", ["folder-F", None], ids=["in-a-folder", "at-the-root"])
    @pytest.mark.parametrize("drive", ["own-drive", "0APG"], ids=["own", "foreign"])
    async def test_an_item_reported_removed_by_one_who_still_opens_its_stored_place_leaves_that_place(
        self, connector, parent, drive
    ) -> None:
        place = {"id": parent, "driveId": drive} if parent else {"id": drive}
        stored, source = self._reported_removed(connector, parent=parent, file=self._google_says(404), place=place, drive=drive)
        user = self._user("bob@example.com")
        connector._foreign_drives_reached = {("0APG", "bob@example.com")}

        # A second report asks Google nothing; it only has the cached access lists dropped again.
        for drops in ([], [call([connector.connector_id])]):
            await connector._drop_reporters_grant(stored, user, {user.email: source}, drive)
            assert connector.data_entities_processor.forget_record_place.await_args_list == [call(stored)]
            assert connector.data_entities_processor._access_changed.await_args_list == drops

        assert source.files_get.await_count + source.drives_get.await_count == 2
        # Only the reporter's own grant goes.
        assert {c.kwargs["user_email"] for c in
                connector.data_entities_processor.delete_permission_from_record.await_args_list} == {"bob@example.com"}

    async def test_a_limited_item_that_has_a_folder_keeps_it_and_asks_google_nothing(self, connector) -> None:
        stored, source = self._reported_removed(
            connector, parent="folder-F", file=self._google_says(404), place={"id": "folder-F", "driveId": "own-drive"}
        )
        connector.data_entities_processor.inheritance_when_unreadable = AsyncMock(return_value=False)
        user = self._user("bob@example.com")

        await connector._drop_reporters_grant(stored, user, {user.email: source}, "own-drive")

        connector.data_entities_processor.forget_record_place.assert_not_awaited()
        source.files_get.assert_not_awaited()

    @pytest.mark.parametrize("read", ["get_record_by_external_id", "inheritance_when_unreadable"])
    @pytest.mark.parametrize("parent", ["folder-F", None], ids=["in-a-folder", "at-the-root"])
    async def test_a_store_read_that_fails_once_settles_nothing_and_the_next_report_checks_the_place(
        self, connector, parent, read
    ) -> None:
        """As the stores do, the read answers "nothing there" unless it is told to raise."""
        place = {"id": parent, "driveId": "own-drive"} if parent else {"id": "own-drive"}
        stored, source = self._reported_removed(connector, parent=parent, file=self._google_says(404), place=place)
        dep, user = connector.data_entities_processor, self._user("bob@example.com")
        works = getattr(dep, read)

        def fails(*_: object, raise_on_error: bool = False, **__: object) -> None:
            if raise_on_error:
                raise ConnectionError("the store did not answer")

        setattr(dep, read, AsyncMock(side_effect=fails))
        with pytest.raises(_RemovalUndecided):  # the change is held and read again
            await connector._drop_reporters_grant(stored, user, {user.email: source}, "own-drive")
        dep.forget_record_place.assert_not_awaited()
        dep._access_changed.assert_not_awaited()
        source.files_get.assert_not_awaited()

        setattr(dep, read, works)
        await connector._drop_reporters_grant(stored, user, {user.email: source}, "own-drive")
        dep.forget_record_place.assert_awaited_once_with(stored)

    OTHER_PLACE: ClassVar[dict] = {"driveId": "own-drive", "parents": ["folder-L"]}
    NO_PLACE: ClassVar[dict] = {"driveId": "own-drive"}

    @pytest.mark.parametrize(("opener", "manager", "settled", "leaves"), [
        ({"driveId": "own-drive", "parents": ["folder-F"]}, None, True, False),
        (OTHER_PLACE, None, True, True),
        ({"driveId": "elsewhere", "parents": ["folder-F"]}, None, True, True),
        (NO_PLACE, {"driveId": "own-drive", "parents": ["folder-F"]}, True, False),
        (NO_PLACE, OTHER_PLACE, True, True),
        (NO_PLACE, NO_PLACE, False, False),
        (NO_PLACE, None, False, False),
    ], ids=["same-folder", "other-folder", "other-drive", "manager-same", "manager-other", "manager-not-shown", "no-manager"])
    @pytest.mark.parametrize("reporter", ["not-synced", "suspended"])
    async def test_a_listed_item_whose_reporter_cannot_be_asked_is_checked_as_another_member(
        self, connector, opener, manager, settled, leaves, reporter
    ) -> None:
        from app.connectors.sources.google.drive.team.connector import _Settled

        stored, _ = self._reported_removed(connector, parent="folder-F", file={}, place={})
        opens = MagicMock(files_get=AsyncMock(return_value=dict(opener, id="file-1")))
        manages = MagicMock(files_get=AsyncMock(return_value=manager))
        amy, max_ = self._user("Amy@example.com"), self._user("max@example.com")
        bob = self._user("Bob@example.com")
        bob.is_active = False  # still among the listed users, but Google refuses to answer for them
        connector.synced_users = [amy, max_, bob]
        user = bob if reporter == "suspended" else None
        connector.data_entities_processor.get_all_active_users = AsyncMock(return_value=connector.synced_users)
        connector._removal_candidates = AsyncMock(return_value=[amy])
        connector._drive_sharing_readers = AsyncMock(return_value=["max@example.com"] if manager else [])
        connector._drive_member_email_list = AsyncMock(return_value=["amy@example.com", "max@example.com"][:1 + bool(manager)])
        connector._build_user_drive_data_source = AsyncMock(side_effect=lambda u: {amy.email: opens, max_.email: manages}[u.email])

        got = await connector._apply_shared_drive_removal("file-1", user, "own-drive", None, ask_audience=True)

        # An undecided one stays on the list.
        assert got is ((_Settled.LOST if user else _Settled.KEPT) if settled else _Settled.UNDECIDED)
        dropped = connector.data_entities_processor.delete_permission_from_record.await_args_list
        assert [c.kwargs["user_email"] for c in dropped] == (["Bob@example.com"] if user else [])
        assert connector.data_entities_processor.forget_record_place.await_args_list == ([call(stored)] if leaves else [])

    @pytest.mark.parametrize("parent", ["folder-F", None], ids=["lost-the-folder", "left-the-drive"])
    @pytest.mark.parametrize("answer", [(404, "notFound"), (403, "insufficientFilePermissions")], ids=["404", "403"])
    async def test_an_item_whose_reporter_lost_its_folder_or_drive_too_keeps_its_place(self, connector, parent, answer) -> None:
        stored, source = self._reported_removed(
            connector, parent=parent, file=self._google_says(404), place=self._google_says(*answer)
        )
        user = self._user("bob@example.com")

        await connector._drop_reporters_grant(stored, user, {user.email: source}, "own-drive")

        connector.data_entities_processor.forget_record_place.assert_not_awaited()

    @pytest.mark.parametrize("which", ["file", "place"])
    @pytest.mark.parametrize("failure", [(403, "userRateLimitExceeded"), (429, "rateLimitExceeded"), (500, "backendError"), None],
                             ids=["rate-limit-403", "429", "500", "timeout"])
    async def test_an_answer_that_is_not_definite_keeps_the_place_and_leaves_the_removal_undecided(
        self, connector, which, failure
    ) -> None:
        error = self._google_says(*failure) if failure else TimeoutError("no answer")
        answers = {"file": self._google_says(404), "place": {"id": "folder-F", "driveId": "own-drive"}, which: error}
        stored, source = self._reported_removed(connector, parent="folder-F", **answers)
        user = self._user("bob@example.com")

        with pytest.raises(_RemovalUndecided):  # read again next run, and listed to check later past the limit
            await connector._drop_reporters_grant(stored, user, {user.email: source}, "own-drive")

        connector.data_entities_processor.forget_record_place.assert_not_awaited()

    @pytest.mark.parametrize("walked", [True, False], ids=["the-drives-feed-is-read-for-them", "it-is-not"])
    @pytest.mark.parametrize("answered", [True, False], ids=["answered", "google-fails"])
    async def test_a_users_own_feed_takes_an_item_out_of_its_place_and_is_not_held_by_one_google_fails_for(
        self, connector, walked, answered
    ) -> None:
        """Asked whether or not their pass over the drive has a checkpoint: one listed from the start reports no removal."""
        stored, source = self._reported_removed(
            connector, parent="folder-F", file=self._google_says(404 if answered else 500),
            place={"id": "folder-F", "driveId": "own-drive"},
        )
        user = self._user("bob@example.com")
        connector._drives_walked = {("own-drive", "bob@example.com")} if walked else set()
        connector._park_undecided_removal = AsyncMock()

        with contextlib.nullcontext() if answered or walked else pytest.raises(_RemovalUndecided):
            await connector._drop_reporters_grant(stored, user, {user.email: source}, "own-drive", own_feed=True)

        assert connector.data_entities_processor.forget_record_place.await_count == (1 if answered else 0)
        parked = [c.args for c in connector._park_undecided_removal.await_args_list]
        assert parked == ([(connector._undecided_key(user, "own-drive"), "file-1:own-drive")] if walked and not answered else [])
        connector.data_entities_processor.delete_permission_from_record.assert_awaited_once()

    @pytest.mark.parametrize("outcome", ["undecided", "fails", "settled"])
    async def test_each_run_names_the_removed_files_that_are_still_undecided(self, connector, outcome) -> None:
        from app.connectors.sources.google.drive.team.connector import _Settled

        stored, source = self._reported_removed(
            connector, parent="folder-F", file=self._google_says(404), place={"id": "folder-F", "driveId": "own-drive"}
        )
        user = self._user("bob@example.com")
        key = connector._undecided_key(user, "own-drive")
        await connector._park_undecided_removal(key, "file-1:own-drive")
        settle = AsyncMock(side_effect=RuntimeError("no answer") if outcome == "fails" else None,
                           return_value=_Settled.UNDECIDED if outcome == "undecided" else _Settled.LOST)

        for _ in range(2):
            connector.logger = MagicMock()
            await connector._recheck_undecided_removals(key, user, source, settle)
            named = [c.args[0] for c in connector.logger.warning.call_args_list if "still undecided" in c.args[0]]
            assert [("file-1" in line, key in line) for line in named] == ([] if outcome == "settled" else [(True, True)])

    @pytest.mark.parametrize("gone", [True, False], ids=["already-deleted", "still-opens-it"])
    async def test_a_deleted_item_or_one_the_reporter_still_opens_is_not_moved(self, connector, gone) -> None:
        stored, source = self._reported_removed(
            connector, parent="folder-F", file={"id": "file-1"}, place={"id": "folder-F", "driveId": "own-drive"}
        )
        if gone:
            connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        user = self._user("bob@example.com")

        await connector._drop_reporters_grant(stored, user, {user.email: source}, "own-drive")

        connector.data_entities_processor.forget_record_place.assert_not_awaited()
        assert source.files_get.await_count == (0 if gone else 1)

    async def test_a_new_item_of_an_own_drive_with_a_hidden_folder_keeps_the_viewers_own_grant(self, connector) -> None:
        metadata = self._own_drive_viewer(connector, None, inherits=False)

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="own-drive", is_shared_drive=True
        )

        assert result.record.inherit_permissions is False
        assert [p.email for p in result.new_permissions] == ["viewer@example.com"]

    async def test_a_managers_read_is_not_shared_between_readers_who_see_the_folder_and_who_do_not(self, connector) -> None:
        connector._drive_member_email_list = AsyncMock(return_value=["a@example.com", "b@example.com"])
        connector._read_as_drive_manager = AsyncMock(return_value=(DrivePermissionBatch([], saw_permission_details=True), False, []))

        for email, hidden in (("a@example.com", True), ("b@example.com", False), ("b@example.com", True)):
            await connector._permissions_as_drive_manager("file-1", "own-drive", email, {"keep_managers": hidden})

        assert [c.args[3]["keep_managers"] for c in connector._read_as_drive_manager.await_args_list] == [True, False]

    async def test_nothing_is_asked_or_written_while_the_source_access_is_not_copied(self, connector) -> None:
        state = self._store(connector)
        connector._copies_no_source_access = AsyncMock(return_value=True)

        await connector._note_foreign_drives_reached(self._user("v@example.com"), [self.FOREIGN])
        await connector._prune_foreign_drives()
        await connector._read_reopened_drives_again()
        await connector._check_foreign_limited_subtrees()

        assert state == {}
        connector._shared_drive_exists.assert_not_awaited()
        connector.drive_delta_sync_point.read_sync_point.assert_not_awaited()
        connector.data_entities_processor.on_new_record_groups.assert_not_awaited()

    async def test_a_failed_removal_does_not_stop_the_other_members_check(self, connector) -> None:
        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        await connector._note_foreign_drives_reached(self._user("b@example.com"), [self.FOREIGN])
        dep = self._limited_tree(connector)
        connector._sync_ledger = MagicMock()
        connector._leaver_still_opens = AsyncMock(return_value=False)

        async def delete(record_id: str, email: str, _connector_id: str) -> None:
            if email == "a@example.com":
                raise RuntimeError("graph down")

        dep.delete_permission_from_record = AsyncMock(side_effect=delete)
        connector._foreign_limited_folders = {("0APG", "folder-F")}

        await connector._check_foreign_limited_subtrees()

        tried = sorted(c.args[:2] for c in dep.delete_permission_from_record.await_args_list)
        assert ("rec-1", "b@example.com") in tried and ("rec-F", "b@example.com") in tried
        assert json.loads(state["foreign_limited_subtrees"]["folders"]) == [["0APG", "folder-F"]]

    async def test_an_item_moved_to_another_drive_with_its_parent_hidden_drops_the_old_folder(self, connector) -> None:
        self._store(connector)
        item = MagicMock(id="rec-1", external_record_group_id="0OLD", parent_external_record_id="old-folder",
                         parent_record_type=RecordType.FILE, record_name="test.txt")
        metadata = self._viewer_item(connector, parents=["x"], records={"file-1": item})
        del metadata["parents"]

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="0APG", is_shared_drive=True
        )

        assert result.record.parent_external_record_id != "old-folder"

    async def test_a_leaver_cleanup_that_fails_partway_resumes_where_it_stopped(self, connector) -> None:
        import app.connectors.sources.google.drive.team.connector as team

        state = self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        connector._sync_ledger = MagicMock()
        dep = connector.data_entities_processor
        dep.get_record_group_by_external_id = AsyncMock(side_effect=lambda _c, ext: MagicMock(id="group-d") if ext == "0APG" else None)
        dep.delete_permission_from_record = AsyncMock()
        pages = {None: [MagicMock(id="r1"), MagicMock(id="r2")], "r2": RuntimeError("quota")}

        async def page(*_a: object, after_key: str | None = None, **_k: object) -> list:
            result = pages[after_key]
            if isinstance(result, Exception):
                raise result
            return result

        dep.get_records_by_status = AsyncMock(side_effect=page)
        with patch.object(team, "FOREIGN_DRIVE_PAGE_SIZE", 2):
            await connector._note_foreign_drives_reached(self._user("a@example.com"), [])
            assert _drives(state)["0APG"]["cursors"] == {"a@example.com": "r2"}

            self._next_run(connector)
            pages["r2"] = [MagicMock(id="r3")]
            dep.get_records_by_status.reset_mock()
            await connector._note_foreign_drives_reached(self._user("b@example.com"), [])

        assert dep.get_records_by_status.await_args_list[0].kwargs["after_key"] == "r2"
        assert "cursors" not in _drives(state)["0APG"] and _drives(state)["0APG"].get("leavers", []) == []

    async def test_a_shared_drive_item_whose_parent_is_hidden_keeps_its_stored_folder(self, connector) -> None:
        """Drive leaves `parents` out when the reader cannot see the folder: filed at the drive's root instead, the
        item would hang off the drive's group, and every member would reach a file below a limited folder."""
        self._store(connector)
        item = MagicMock(id="rec-1", external_record_group_id="0APG", parent_external_record_id="folder-L",
                         parent_record_type=RecordType.FILE, record_name="test.txt")
        metadata = self._viewer_item(connector, parents=["x"], records={"file-1": item})
        del metadata["parents"]

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="viewer@example.com", drive_id="0APG", is_shared_drive=True
        )

        assert result.record.parent_external_record_id == "folder-L"

    async def test_a_leaver_with_no_grant_on_a_file_is_neither_asked_nor_removed(self, connector) -> None:
        self._store(connector)
        await connector._note_foreign_drives_reached(self._user("a@example.com"), [self.FOREIGN])
        connector.synced_users = [self._user("a@example.com")]
        dep = connector.data_entities_processor
        dep.get_record_group_by_external_id = AsyncMock(side_effect=lambda _c, ext: MagicMock(id="group-d") if ext == "0APG" else None)
        dep.get_records_by_status = AsyncMock(side_effect=[[MagicMock(id="rec-1")], []])
        dep.get_roles_on_record = AsyncMock(return_value=({"b@example.com": "READER"}, {}))
        dep.delete_permission_from_record = AsyncMock()
        connector._leaver_still_opens = AsyncMock(return_value=False)

        await connector._note_foreign_drives_reached(self._user("a@example.com"), [])

        connector._leaver_still_opens.assert_not_awaited()
        dep.delete_permission_from_record.assert_not_awaited()
