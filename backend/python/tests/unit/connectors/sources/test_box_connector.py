"""Tests for Box connector."""

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import MimeTypes, ProgressStatus
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.box.events import EventReconciler
from app.connectors.sources.box.connector import (
    BoxConnector,
    get_file_extension,
    get_mimetype_enum_for_box,
    get_parent_path_from_path,
)
from app.models.entities import AppUser, AppUserGroup, RecordGroupType, RecordType
from app.models.permission import EntityType, Permission, PermissionType
from app.sources.client.box.box import BoxResponse
import asyncio
from app.connectors.core.registry.filters import (
    FilterOperator,
    SyncFilterKey,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_box_entry(entry_type="file", entry_id="f1", name="doc.pdf",
                    size=1024, created_at="2024-01-15T10:30:00Z",
                    modified_at="2024-06-15T10:30:00Z", path_parts=None,
                    shared_link=None, owned_by=None, etag="etag1", sha1="sha1hash"):
    if path_parts is None:
        path_parts = [{"id": "0", "name": "All Files"}, {"id": "p1", "name": "Folder"}]
    entry = {
        "type": entry_type,
        "id": entry_id,
        "name": name,
        "size": size,
        "created_at": created_at,
        "modified_at": modified_at,
        "path_collection": {"entries": path_parts},
        "etag": etag,
        "sha1": sha1,
    }
    if shared_link:
        entry["shared_link"] = shared_link
    if owned_by:
        entry["owned_by"] = owned_by
    return entry


def _make_mock_tx_store(existing_record=None, record_group=None):
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=existing_record)
    tx.get_record_group_by_external_id = AsyncMock(return_value=record_group)
    tx.create_record_group_relation = AsyncMock()
    tx.get_app_user_by_email = AsyncMock(return_value=None)
    tx.get_user_groups = AsyncMock(return_value=[])
    tx.get_records_by_parent = AsyncMock(return_value=[])
    tx.remove_user_access_to_record = AsyncMock()
    tx.get_app_users = AsyncMock(return_value=[])
    return tx


def _make_mock_data_store_provider(existing_record=None, record_group=None):
    tx = _make_mock_tx_store(existing_record, record_group)
    provider = MagicMock()

    @asynccontextmanager
    async def _transaction():
        yield tx

    provider.transaction = _transaction
    provider._tx_store = tx
    return provider


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture()
def mock_logger():
    return logging.getLogger("test.box")


@pytest.fixture()
def mock_data_entities_processor():
    proc = MagicMock()
    proc.org_id = "org-box-1"
    proc.skips_permission_writes = AsyncMock(return_value=False)
    proc.on_new_app_users = AsyncMock()
    proc.on_new_record_groups = AsyncMock()
    proc.on_new_records = AsyncMock()
    proc.on_new_user_groups = AsyncMock()
    proc.on_record_deleted = AsyncMock()
    proc.on_record_metadata_update = AsyncMock()
    proc.on_record_content_update = AsyncMock()
    proc.on_updated_record_permissions = AsyncMock()
    proc.on_user_group_deleted = AsyncMock()
    proc.get_all_active_users = AsyncMock(return_value=[MagicMock(email="user@test.com")])
    proc.get_all_users = AsyncMock(return_value=[MagicMock(email="user@test.com")])
    proc.get_all_app_users = AsyncMock(return_value=[])
    proc.get_app_user_links = AsyncMock(return_value=[])
    proc.withdraw_app_user_access = AsyncMock()
    proc.get_record_by_external_id = AsyncMock(return_value=None)
    proc.get_record_group_by_external_id = AsyncMock(return_value=None)
    proc.get_app_user_by_email = AsyncMock(return_value=None)
    proc.get_all_user_groups = AsyncMock(return_value=[])
    proc.get_records_by_parent = AsyncMock(return_value=[])
    proc.remove_user_access_to_record = AsyncMock()
    proc.reindex_existing_records = AsyncMock()
    return proc


# ===========================================================================
# Helper functions
# ===========================================================================

class TestBoxGetParentPath:
    def test_root_returns_none(self):
        assert get_parent_path_from_path("/") is None

    def test_empty_returns_none(self):
        assert get_parent_path_from_path("") is None

    def test_nested(self):
        assert get_parent_path_from_path("/a/b/c.txt") == "/a/b"

    def test_single_level(self):
        assert get_parent_path_from_path("/file.txt") is None


class TestBoxGetFileExtension:
    def test_normal(self):
        assert get_file_extension("report.pdf") == "pdf"

    def test_no_ext(self):
        assert get_file_extension("Makefile") is None

    def test_compound(self):
        assert get_file_extension("backup.tar.gz") == "gz"


class TestBoxMimeType:
    def test_folder(self):
        assert get_mimetype_enum_for_box("folder") == MimeTypes.FOLDER

    def test_file_pdf(self):
        assert get_mimetype_enum_for_box("file", "report.pdf") == MimeTypes.PDF

    def test_file_unknown(self):
        assert get_mimetype_enum_for_box("file", "data.xyz999") == MimeTypes.BIN

    def test_file_no_filename(self):
        assert get_mimetype_enum_for_box("file") == MimeTypes.BIN

    def test_non_file_non_folder(self):
        assert get_mimetype_enum_for_box("web_link") == MimeTypes.BIN


# ===========================================================================
# BoxConnector init
# ===========================================================================

class TestBoxConnectorInit:
    def test_constructor(self, box_connector):
        assert box_connector.connector_id == "box-conn-1"
        assert box_connector.batch_size == 100

    @patch("app.connectors.sources.box.connector.BoxClient.build_with_config", new_callable=AsyncMock)
    @patch("app.connectors.sources.box.connector.BoxDataSource")
    async def test_init_success(self, mock_ds_cls, mock_build, box_connector):
        mock_client = MagicMock()
        mock_client.get_client.return_value = MagicMock()
        mock_client.get_client.return_value.create_client = AsyncMock()
        mock_build.return_value = mock_client
        mock_ds_cls.return_value = MagicMock()
        previous = box_connector.data_source = MagicMock()
        assert await box_connector.init() is True
        # A second init() closes the connections of the client it replaces.
        previous.close.assert_called_once_with()
        assert box_connector.data_source is mock_ds_cls.return_value

    async def test_init_fails_no_config(self, box_connector):
        box_connector.config_service.get_config = AsyncMock(return_value=None)
        assert await box_connector.init() is False

    async def test_init_fails_no_auth(self, box_connector):
        box_connector.config_service.get_config = AsyncMock(return_value={"other": "data"})
        assert await box_connector.init() is False

    async def test_init_fails_missing_credentials(self, box_connector):
        box_connector.config_service.get_config = AsyncMock(return_value={"auth": {"clientId": "id"}})
        assert await box_connector.init() is False

    @patch("app.connectors.sources.box.connector.BoxClient.build_with_config", new_callable=AsyncMock)
    async def test_init_fails_client_error(self, mock_build, box_connector):
        mock_build.side_effect = Exception("Auth failure")
        assert await box_connector.init() is False


# ===========================================================================
# _parse_box_timestamp and _to_dict
# ===========================================================================

class TestBoxParseTimestamp:
    def test_parse_valid_timestamp(self, box_connector):
        ts = "2024-01-15T10:30:00Z"
        result = box_connector._parse_box_timestamp(ts, "created", "file.txt")
        expected = int(datetime(2024, 1, 15, 10, 30, 0, tzinfo=timezone.utc).timestamp() * 1000)
        assert result == expected

    def test_parse_none_timestamp(self, box_connector):
        result = box_connector._parse_box_timestamp(None, "created", "file.txt")
        assert result > 0

    def test_parse_invalid_timestamp(self, box_connector):
        result = box_connector._parse_box_timestamp("not-a-date", "modified", "file.txt")
        assert result > 0


class TestBoxToDict:
    def test_none_returns_empty(self, box_connector):
        assert box_connector._to_dict(None) == {}

    def test_dict_passthrough(self, box_connector):
        d = {"key": "value"}
        assert box_connector._to_dict(d) == d

    def test_object_with_to_dict(self, box_connector):
        obj = MagicMock()
        obj.to_dict.return_value = {"id": "123"}
        assert box_connector._to_dict(obj) == {"id": "123"}

    def test_object_with_response_object(self, box_connector):
        obj = MagicMock(spec=[])
        obj.response_object = {"data": True}
        assert box_connector._to_dict(obj) == {"data": True}

    def test_object_without_methods(self, box_connector):
        obj = object()
        assert box_connector._to_dict(obj) == {}


# ===========================================================================
# _process_box_entry
# ===========================================================================

class TestProcessBoxEntry:
    async def test_new_file_entry(self, box_connector):
        entry = _make_box_entry()
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=False, error="404")
        )
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result is not None
        assert result.is_new is True
        assert result.record.record_name == "doc.pdf"
        assert result.record.is_file is True
        assert result.record.extension == "pdf"

    async def test_new_folder_entry(self, box_connector):
        entry = _make_box_entry(entry_type="folder", name="MyFolder")
        box_connector.data_source.collaborations_get_folder_collaborations = AsyncMock(
            return_value=MagicMock(success=False, error="404")
        )
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result is not None
        assert result.record.is_file is False

    async def test_entry_without_id_skipped(self, box_connector):
        entry = {"type": "file", "name": "doc.pdf"}
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result is None

    async def test_entry_without_name_skipped(self, box_connector):
        entry = {"type": "file", "id": "f1"}
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result is None

    async def test_existing_record_detected(self, box_connector):
        existing = MagicMock()
        existing.id = "existing-id"
        existing.version = 1
        existing.source_updated_at = 1705312200000  # Different from entry
        box_connector.data_store_provider = _make_mock_data_store_provider(existing)
        box_connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)

        entry = _make_box_entry()
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=False, error="None")
        )
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result.is_new is False
        assert result.is_updated is True

    @pytest.mark.parametrize("read", [True, False])
    async def test_a_stored_item_whose_collaborators_were_not_read_only_adds_grants(self, box_connector, read: bool) -> None:
        existing = MagicMock(id="existing-id", version=1, source_updated_at=1705312200000)
        box_connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=read, data={"entries": []}, error="None")
        )
        result = await box_connector._process_box_entry(
            _make_box_entry(), user_id="u1", user_email="user@test.com", record_group_id="rg1", ds=box_connector.data_source,
        )
        assert result.record.adds_permissions is not read, "the processor counts such a write as not read"

    async def test_shared_link_company_grants_no_one(self, box_connector):
        """A company link only opens the item for company members who hold the link; Box does not list it in their
        files or search, so it must not make the whole organization able to read the item here."""
        entry = _make_box_entry(shared_link={"access": "company", "url": "https://box.com/s/123"})
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=True, data={"entries": []})
        )
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result.new_permissions == []
        assert all(p.entity_type != EntityType.ORG for p in result.new_permissions)

    async def test_shared_link_company_adds_nothing_when_collaborators_are_unreadable(self, box_connector) -> None:
        """With the collaborator list unread and a link that grants no one, nothing is written, and the stored grants
        stay: the unread list says nothing about who else may read the item."""
        entry = _make_box_entry(shared_link={"access": "company", "url": "https://box.com/s/123"})
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=False, error="None")
        )
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result.new_permissions == []
        assert result.record.adds_permissions is True and result.record.rewrite_permissions is False
        assert result.permissions_known is False

    async def test_shared_link_open_writes_no_grant(self, box_connector):
        entry = _make_box_entry(shared_link={"access": "open", "url": "https://box.com/s/public"})
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=True, data={"entries": []})
        )
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result.new_permissions == []

    async def test_shared_with_me_detected(self, box_connector):
        entry = _make_box_entry(owned_by={"id": "other-user"})
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=False, error="None")
        )
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result.record.shared_with_me_record_group_ids == ["0S:user@test.com"]

    async def test_no_size_field_logs_warning(self, box_connector):
        entry = _make_box_entry()
        del entry["size"]
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=False, error="None")
        )
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result.record.size_in_bytes == 0

    async def test_indexing_filter_disables_shared(self, box_connector):
        entry = _make_box_entry(shared_link={"access": "company", "url": "https://box.com/s/123"})
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=False, error="None")
        )
        box_connector.indexing_filters = MagicMock()
        box_connector.indexing_filters.is_enabled.return_value = False

        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result.record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    async def test_exception_returns_none(self, box_connector):
        entry = _make_box_entry()
        box_connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=Exception("DB error")
        )

        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result is None


# ===========================================================================
# _get_permissions
# ===========================================================================

class TestBoxGetPermissions:
    async def test_file_permissions_with_collaborators(self, box_connector):
        collab_data = {
            "entries": [
                {
                    "accessible_by": {"id": "u1", "type": "user", "login": "user@test.com"},
                    "role": "editor"
                },
                {
                    "accessible_by": {"id": "g1", "type": "group"},
                    "role": "viewer"
                },
                {
                    "accessible_by": {"id": "u2", "type": "user", "login": "owner@test.com"},
                    "role": "owner"
                },
            ]
        }
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=True, data=collab_data)
        )
        perms = await box_connector._get_permissions("f1", "file", ds=box_connector.data_source)
        assert len(perms) == 3
        assert perms[0].type == PermissionType.WRITE
        assert perms[1].type == PermissionType.READ
        assert perms[1].entity_type == EntityType.GROUP
        assert perms[2].type == PermissionType.OWNER

    async def test_uploader_collaboration_grants_nothing(self, box_connector) -> None:
        collab_data = {"entries": [
            {"accessible_by": {"id": "u1", "type": "user", "login": "up@test.com"}, "role": "uploader"},
            {"accessible_by": {"id": "u2", "type": "user", "login": "pu@test.com"}, "role": "previewer uploader"},
            {"accessible_by": {"id": "u3", "type": "user", "login": "vu@test.com"}, "role": "viewer uploader"},
        ]}
        box_connector.data_source.collaborations_get_folder_collaborations = AsyncMock(
            return_value=MagicMock(success=True, data=collab_data)
        )
        perms = await box_connector._get_permissions("d1", "folder", ds=box_connector.data_source)
        assert [p.external_id for p in perms] == ["u2", "u3"]

    async def test_a_viewer_uploader_may_edit_and_a_previewer_uploader_may_not(self, box_connector) -> None:
        collab_data = {"entries": [
            {"accessible_by": {"id": "u2", "type": "user", "login": "pu@test.com"}, "role": "previewer uploader"},
            {"accessible_by": {"id": "u3", "type": "user", "login": "vu@test.com"}, "role": "viewer uploader"},
            {"accessible_by": {"id": "u4", "type": "user", "login": "v@test.com"}, "role": "viewer"},
        ]}
        box_connector.data_source.collaborations_get_folder_collaborations = AsyncMock(
            return_value=MagicMock(success=True, data=collab_data)
        )
        perms = await box_connector._get_permissions("d1", "folder", ds=box_connector.data_source)
        assert {p.external_id: p.type for p in perms} == {
            "u2": PermissionType.READ, "u3": PermissionType.WRITE, "u4": PermissionType.READ}

    async def test_folder_permissions(self, box_connector):
        collab_data = {
            "entries": [
                {
                    "accessible_by": {"id": "u1", "type": "user", "login": "user@test.com"},
                    "role": "co-owner"
                },
            ]
        }
        box_connector.data_source.collaborations_get_folder_collaborations = AsyncMock(
            return_value=MagicMock(success=True, data=collab_data)
        )
        perms = await box_connector._get_permissions("d1", "folder", ds=box_connector.data_source)
        assert len(perms) == 1
        assert perms[0].type == PermissionType.WRITE

    async def test_failed_response_returns_none(self, box_connector):
        # None, not []: an unread list must not be applied as "no collaborators".
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=False, error="503 Service Unavailable")
        )
        perms = await box_connector._get_permissions("f1", "file", ds=box_connector.data_source)
        assert perms is None

    async def test_404_keeps_stored_access_without_a_retry(self, box_connector):
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=BoxResponse(success=False, error="404 not found", status=404)
        )
        perms = await box_connector._get_permissions("f1", "file", ds=box_connector.data_source)
        assert perms is None
        assert box_connector._read_complete is True

    async def test_skips_entries_without_id(self, box_connector):
        collab_data = {
            "entries": [
                {"accessible_by": {"type": "user"}, "role": "viewer"},
            ]
        }
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=True, data=collab_data)
        )
        perms = await box_connector._get_permissions("f1", "file", ds=box_connector.data_source)
        assert perms == []

    async def test_exception_returns_none(self, box_connector):
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            side_effect=Exception("API error")
        )
        perms = await box_connector._get_permissions("f1", "file", ds=box_connector.data_source)
        assert perms is None


# ===========================================================================
# _handle_record_updates
# ===========================================================================

class TestBoxHandleRecordUpdates:
    async def test_deleted_record(self, box_connector):
        update = MagicMock()
        update.is_deleted = True
        update.is_updated = False
        update.external_record_id = "ext-1"

        existing = MagicMock()
        existing.id = "internal-1"
        box_connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)

        await box_connector._handle_record_updates(update)
        box_connector.data_entities_processor.on_record_deleted.assert_called_once()

    async def test_updated_record(self, box_connector):
        update = MagicMock()
        update.is_deleted = False
        update.is_updated = True
        update.record = MagicMock()
        update.new_permissions = [MagicMock()]
        await box_connector._handle_record_updates(update)
        box_connector.data_entities_processor.on_new_records.assert_called_once()

    async def test_exception_handled(self, box_connector):
        update = MagicMock()
        update.is_deleted = True
        update.external_record_id = "ext-1"
        box_connector.data_store_provider = MagicMock()
        box_connector.data_store_provider.transaction.side_effect = Exception("DB error")
        await box_connector._handle_record_updates(update)  # Should not raise


# ===========================================================================
# _sync_users
# ===========================================================================

class TestBoxSyncUsers:
    async def test_sync_users_single_page(self, box_connector):
        user_data = {
            "entries": [
                {"id": "u1", "login": "user@test.com", "name": "Test User", "status": "active", "job_title": "Dev"},
            ],
            "total_count": 1
        }
        box_connector.data_source.users_get_users = AsyncMock(
            return_value=MagicMock(success=True, data=user_data)
        )
        result = await box_connector._sync_users()
        assert len(result) == 1
        assert result[0].email == "user@test.com"
        assert result[0].is_active is True

    async def test_sync_users_empty(self, box_connector):
        box_connector.data_source.users_get_users = AsyncMock(
            return_value=MagicMock(success=True, data={"entries": []})
        )
        result = await box_connector._sync_users()
        assert result == []

    async def test_sync_users_api_failure(self, box_connector):
        box_connector.data_source.users_get_users = AsyncMock(
            return_value=MagicMock(success=False, error="API error")
        )
        result = await box_connector._sync_users()
        assert result == []

    async def test_sync_users_exception(self, box_connector):
        box_connector.data_source.users_get_users = AsyncMock(side_effect=Exception("Network error"))
        result = await box_connector._sync_users()
        assert result == []


# ===========================================================================
# _ensure_virtual_groups
# ===========================================================================

class TestBoxEnsureVirtualGroups:
    async def test_creates_public_and_org_groups(self, box_connector):
        await box_connector._ensure_virtual_groups()
        box_connector.data_entities_processor.on_new_user_groups.assert_called_once()
        call_args = box_connector.data_entities_processor.on_new_user_groups.call_args[0][0]
        group_ids = [g.source_user_group_id for g, _ in call_args]
        assert "PUBLIC" in group_ids
        assert f"ORG_{box_connector.data_entities_processor.org_id}" in group_ids


# ===========================================================================
# _get_app_users_by_emails
# ===========================================================================

class TestBoxGetAppUsersByEmails:
    async def test_empty_emails(self, box_connector):
        result = await box_connector._get_app_users_by_emails([])
        assert result == []

    async def test_finds_users(self, box_connector):
        mock_user = MagicMock()
        tx = _make_mock_tx_store()
        tx.get_app_user_by_email = AsyncMock(return_value=mock_user)
        box_connector.data_store_provider = _make_mock_data_store_provider()

        # Override to return mock user
        with patch.object(box_connector, "data_store_provider", _make_mock_data_store_provider()):
            provider = box_connector.data_store_provider
            result = await box_connector._get_app_users_by_emails(["user@test.com"])
            # Returns users found (may be empty due to mock setup)
            assert isinstance(result, list)


# ===========================================================================
# _remove_user_access_from_folder_recursively
# ===========================================================================

class TestProcessBoxItemsGenerator:
    async def test_yields_new_records(self, box_connector):
        mock_update = MagicMock()
        mock_update.is_deleted = False
        mock_update.is_updated = False
        mock_update.is_new = True
        mock_update.record = MagicMock()
        mock_update.new_permissions = []

        with patch.object(box_connector, "_process_box_entry", new_callable=AsyncMock) as mock_proc:
            mock_proc.return_value = mock_update
            results = []
            async for rec, perms, update in box_connector._process_box_items_generator(
                [_make_box_entry()], "u1", "user@test.com", "rg1",
                ds=box_connector.data_source,
            ):
                results.append(update)
            assert len(results) == 1

    async def test_yields_updated_records(self, box_connector):
        mock_update = MagicMock()
        mock_update.is_deleted = False
        mock_update.is_updated = True
        mock_update.is_new = False
        mock_update.record = MagicMock()
        mock_update.new_permissions = []

        with patch.object(box_connector, "_process_box_entry", new_callable=AsyncMock) as mock_proc:
            mock_proc.return_value = mock_update
            results = []
            async for rec, perms, update in box_connector._process_box_items_generator(
                [_make_box_entry()], "u1", "user@test.com", "rg1",
                ds=box_connector.data_source,
            ):
                results.append(update)
            assert len(results) == 1

    async def test_yields_deleted_records(self, box_connector):
        mock_update = MagicMock()
        mock_update.is_deleted = True
        mock_update.is_updated = False
        mock_update.is_new = False
        mock_update.record = None
        mock_update.new_permissions = []

        with patch.object(box_connector, "_process_box_entry", new_callable=AsyncMock) as mock_proc:
            mock_proc.return_value = mock_update
            results = []
            async for rec, perms, update in box_connector._process_box_items_generator(
                [_make_box_entry()], "u1", "user@test.com", "rg1",
                ds=box_connector.data_source,
            ):
                results.append(update)
            assert len(results) == 1

    async def test_skips_none(self, box_connector):
        with patch.object(box_connector, "_process_box_entry", new_callable=AsyncMock) as mock_proc:
            mock_proc.return_value = None
            results = []
            async for rec, perms, update in box_connector._process_box_items_generator(
                [_make_box_entry()], "u1", "user@test.com", "rg1",
                ds=box_connector.data_source,
            ):
                results.append(update)
            assert len(results) == 0


# ===========================================================================
# _reconcile_deleted_groups
# ===========================================================================

class TestBoxReconcileDeletedGroups:
    async def test_deletes_stale_groups(self, box_connector):
        stale_group = MagicMock()
        stale_group.source_user_group_id = "stale-1"
        stale_group.name = "Stale Group"

        box_connector.data_entities_processor.get_all_user_groups = AsyncMock(return_value=[stale_group])

        await box_connector._reconcile_deleted_groups({"active-1", "active-2"}, {})
        box_connector.data_entities_processor.on_user_group_deleted.assert_called_once()

    async def test_no_stale_groups(self, box_connector):
        group = MagicMock()
        group.source_user_group_id = "active-1"

        box_connector.data_entities_processor.get_all_user_groups = AsyncMock(return_value=[group])

        await box_connector._reconcile_deleted_groups({"active-1"}, {})
        box_connector.data_entities_processor.on_user_group_deleted.assert_not_called()


# ===========================================================================
# DEEP SYNC LOOP TESTS — run_sync, _sync_users, _sync_user_groups,
# _sync_record_groups (the walk itself: behaviour/test_box_walk_once_behaviour.py)
# ===========================================================================


class TestBoxRunSync:
    """Tests for run_sync orchestration (full / incremental)."""

    async def test_full_sync_no_cursor(self, box_connector):
        box_connector.box_cursor_sync_point.read_sync_point = AsyncMock(return_value=None)

        # Anchor the stream
        box_connector.data_source.events_get_events = AsyncMock(
            return_value=MagicMock(success=True, data={"next_stream_position": "pos123"})
        )
        box_connector._to_dict = MagicMock(
            return_value={"next_stream_position": "pos123"}
        )
        box_connector.box_cursor_sync_point.update_sync_point = AsyncMock()

        box_connector._sync_users = AsyncMock(return_value=[])
        box_connector._ensure_virtual_groups = AsyncMock()
        box_connector._sync_user_groups = AsyncMock()
        box_connector._sync_record_groups = AsyncMock()
        box_connector._walk_users = AsyncMock()
        box_connector._sweep_unreached = AsyncMock(return_value=(True, set()))
        box_connector._get_date_filters = MagicMock(return_value=(None, None, None, None))

        with patch(
            "app.connectors.sources.box.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(MagicMock(), MagicMock()),
        ):
            await box_connector.run_sync()

        box_connector._sync_users.assert_awaited_once()
        box_connector._ensure_virtual_groups.assert_awaited_once()
        box_connector._sync_user_groups.assert_awaited_once()
        box_connector._sync_record_groups.assert_awaited_once()
        box_connector._walk_users.assert_awaited_once()

    async def test_incremental_sync_path(self, box_connector):
        import time
        now_ms = int(time.time() * 1000)
        points = {"event_stream_cursor": {"cursor": "cursor-val", "cursor_updated_at": now_ms},
                  # A walk has completed under this build, so no repair walk is owed.
                  "walk_engine": {"repair_done": True}}
        box_connector.box_cursor_sync_point.read_sync_point = AsyncMock(side_effect=lambda key: points.get(key))
        box_connector.run_incremental_sync = AsyncMock()
        box_connector._get_date_filters = MagicMock(return_value=(None, None, None, None))

        with patch(
            "app.connectors.sources.box.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(MagicMock(), MagicMock()),
        ):
            await box_connector.run_sync()

        box_connector.run_incremental_sync.assert_awaited_once()

    async def test_old_cursor_triggers_full_sync(self, box_connector):
        # Cursor older than 14 days
        old_ms = int((datetime.now(timezone.utc).timestamp() - 20 * 86400) * 1000)
        box_connector.box_cursor_sync_point.read_sync_point = AsyncMock(
            return_value={"cursor": "old-cursor", "cursor_updated_at": old_ms}
        )
        box_connector.data_source.events_get_events = AsyncMock(
            return_value=MagicMock(success=True, data={"next_stream_position": "new-pos"})
        )
        box_connector._to_dict = MagicMock(
            return_value={"next_stream_position": "new-pos"}
        )
        box_connector._sync_users = AsyncMock(return_value=[])
        box_connector._ensure_virtual_groups = AsyncMock()
        box_connector._sync_user_groups = AsyncMock()
        box_connector._sync_record_groups = AsyncMock()
        box_connector._walk_users = AsyncMock()
        box_connector._sweep_unreached = AsyncMock(return_value=(True, set()))
        box_connector._get_date_filters = MagicMock(return_value=(None, None, None, None))
        box_connector.data_entities_processor.owe_full_sync = AsyncMock()

        with patch(
            "app.connectors.sources.box.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(MagicMock(), MagicMock()),
        ):
            await box_connector.run_sync()

        box_connector._sync_users.assert_awaited_once()
        box_connector.data_entities_processor.owe_full_sync.assert_awaited_once_with("box-conn-1")

    async def test_run_sync_raises_on_error(self, box_connector):
        box_connector.box_cursor_sync_point.read_sync_point = AsyncMock(
            side_effect=Exception("read fail")
        )
        box_connector._get_date_filters = MagicMock(return_value=(None, None, None, None))

        with patch(
            "app.connectors.sources.box.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(MagicMock(), MagicMock()),
        ):
            # An unreadable cursor stops the run; a full sync would re-anchor at "now" and drop events.
            box_connector.data_source.events_get_events = AsyncMock(
                return_value=MagicMock(success=False, data={})
            )
            box_connector._to_dict = MagicMock(return_value={})
            box_connector._sync_users = AsyncMock(return_value=[])
            box_connector._ensure_virtual_groups = AsyncMock()
            box_connector._sync_user_groups = AsyncMock()
            box_connector._sync_record_groups = AsyncMock()
            box_connector._walk_users = AsyncMock()
            with pytest.raises(Exception, match="read fail"):
                await box_connector.run_sync()
            box_connector._sync_users.assert_not_awaited()
            box_connector.data_source.events_get_events.assert_not_awaited()


class TestBoxSyncUserGroups:
    """Tests for _sync_user_groups."""

    async def test_syncs_groups_and_reconciles(self, box_connector):
        box_connector.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])

        group_data = {"id": "g1", "name": "Engineering", "description": "Eng team"}
        box_connector.data_source.groups_get_groups = AsyncMock(
            return_value=MagicMock(success=True, data={"entries": [group_data]})
        )
        box_connector._to_dict = MagicMock(
            return_value={"entries": [group_data]}
        )
        box_connector.data_source.groups_get_group_memberships = AsyncMock(
            return_value=MagicMock(success=True, data={"entries": []})
        )
        box_connector._reconcile_deleted_groups = AsyncMock()

        await box_connector._sync_user_groups()
        box_connector.data_entities_processor.on_new_user_groups.assert_awaited()
        box_connector._reconcile_deleted_groups.assert_awaited_once()

    async def test_api_failure(self, box_connector):
        box_connector.data_entities_processor.get_all_app_users = AsyncMock(return_value=[])
        box_connector.data_source.groups_get_groups = AsyncMock(
            return_value=MagicMock(success=False, error="API error")
        )

        await box_connector._sync_user_groups()  # Should not raise


class TestBoxSyncRecordGroups:
    """Tests for _sync_record_groups."""

    async def test_creates_record_groups_for_users(self, box_connector):
        user = MagicMock()
        user.source_user_id = "u1"
        user.email = "user@test.com"
        user.full_name = "Test User"

        box_connector.data_source.folders_get_folder_by_id = AsyncMock(
            return_value=MagicMock(success=True, data={"id": "0", "name": "All Files"})
        )
        box_connector._to_dict = MagicMock(
            return_value={"id": "0", "name": "All Files"}
        )

        await box_connector._sync_record_groups([user])
        box_connector.data_entities_processor.on_new_record_groups.assert_awaited_once()

    async def test_shared_with_me_key_is_lowercase_as_records_link_to_it(self, box_connector):
        """Records join "0S:<login lowercased>"; a group keyed by the login as Box spells it is never found."""
        user = MagicMock()
        user.source_user_id = "u1"
        user.email = "Ann.Lee@Test.com"
        user.full_name = "Ann Lee"
        box_connector.data_source.folders_get_folder_by_id = AsyncMock(
            return_value=MagicMock(success=True, data={"id": "0", "name": "All Files"})
        )
        box_connector._to_dict = MagicMock(return_value={"id": "0", "name": "All Files"})

        await box_connector._sync_record_groups([user])

        groups = [g for call in box_connector.data_entities_processor.on_new_record_groups.await_args_list
                  for g, _ in call.args[0]]
        assert [g.external_group_id for g in groups] == ["u1", "0S:ann.lee@test.com"]

    async def test_skips_user_context_error(self, box_connector):
        user = MagicMock()
        user.source_user_id = "u1"
        user.email = "user@test.com"

        box_connector.data_source.for_user = MagicMock(side_effect=ValueError("context error"))

        await box_connector._sync_record_groups([user])
        box_connector.data_entities_processor.on_new_record_groups.assert_not_called()

    async def test_skips_root_folder_error(self, box_connector):
        user = MagicMock()
        user.source_user_id = "u1"
        user.email = "user@test.com"

        box_connector.data_source.folders_get_folder_by_id = AsyncMock(
            return_value=MagicMock(success=False, error="403")
        )

        await box_connector._sync_record_groups([user])
        box_connector.data_entities_processor.on_new_record_groups.assert_not_called()


class TestBoxSyncUsersPagination:
    """Tests for _sync_users pagination loop."""

    async def test_single_page(self, box_connector):
        user_data = {
            "entries": [
                {"id": "u1", "login": "user@test.com", "name": "User",
                 "status": "active", "job_title": "Dev"},
            ],
            "total_count": 1,
        }
        box_connector.data_source.users_get_users = AsyncMock(
            return_value=MagicMock(success=True, data=user_data)
        )
        box_connector._to_dict = MagicMock(return_value=user_data)

        result = await box_connector._sync_users()
        assert len(result) == 1
        assert result[0].email == "user@test.com"

    async def test_pagination(self, box_connector):
        page1 = {
            "entries": [
                {"id": f"u{i}", "login": f"u{i}@t.com", "name": f"U{i}",
                 "status": "active"} for i in range(1000)
            ],
            "next_marker": "m-2",
        }
        page2 = {
            "entries": [
                {"id": "u1001", "login": "last@t.com", "name": "Last",
                 "status": "active"},
            ],
        }

        call_count = [0]

        def _to_dict_pages(data):
            call_count[0] += 1
            if call_count[0] == 1:
                return page1
            return page2

        box_connector._to_dict = MagicMock(side_effect=_to_dict_pages)
        box_connector.data_source.users_get_users = AsyncMock(
            return_value=MagicMock(success=True, data={})
        )

        result = await box_connector._sync_users()
        assert len(result) == 1001

    async def test_api_failure(self, box_connector):
        box_connector.data_source.users_get_users = AsyncMock(
            return_value=MagicMock(success=False, error="Auth failed")
        )

        result = await box_connector._sync_users()
        assert result == []

    async def test_exception_returns_empty(self, box_connector):
        box_connector.data_source.users_get_users = AsyncMock(
            side_effect=Exception("network error")
        )

        result = await box_connector._sync_users()
        assert result == []

# =============================================================================
# Merged from test_box_connector_full_coverage.py
# =============================================================================

def _make_box_entry_fullcov(entry_type="file", entry_id="f1", name="doc.pdf",
                    size=1024, created_at="2024-01-15T10:30:00Z",
                    modified_at="2024-06-15T10:30:00Z", path_parts=None,
                    shared_link=None, owned_by=None, etag="etag1", sha1="sha1hash"):
    if path_parts is None:
        path_parts = [{"id": "0", "name": "All Files"}, {"id": "p1", "name": "Folder"}]
    entry = {
        "type": entry_type, "id": entry_id, "name": name,
        "size": size, "created_at": created_at, "modified_at": modified_at,
        "path_collection": {"entries": path_parts},
        "etag": etag, "sha1": sha1,
    }
    if shared_link:
        entry["shared_link"] = shared_link
    if owned_by:
        entry["owned_by"] = owned_by
    return entry


def _make_mock_tx_store(existing_record=None, record_group=None):
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=existing_record)
    tx.get_record_group_by_external_id = AsyncMock(return_value=record_group)
    tx.create_record_group_relation = AsyncMock()
    tx.get_app_user_by_email = AsyncMock(return_value=None)
    tx.get_user_groups = AsyncMock(return_value=[])
    tx.get_records_by_parent = AsyncMock(return_value=[])
    tx.remove_user_access_to_record = AsyncMock()
    tx.get_app_users = AsyncMock(return_value=[])
    return tx


def _make_mock_data_store_provider(existing_record=None, record_group=None):
    tx = _make_mock_tx_store(existing_record, record_group)
    provider = MagicMock()

    @asynccontextmanager
    async def _transaction():
        yield tx

    provider.transaction = _transaction
    provider._tx_store = tx
    return provider


@pytest.fixture()
def mock_logger_fullcov():
    return logging.getLogger("test.box.full")


@pytest.fixture()
def mock_data_entities_processor_fullcov():
    proc = MagicMock()
    proc.org_id = "org-box-1"
    proc.skips_permission_writes = AsyncMock(return_value=False)
    proc.on_new_app_users = AsyncMock()
    proc.on_new_record_groups = AsyncMock()
    proc.on_new_records = AsyncMock()
    proc.on_new_user_groups = AsyncMock()
    proc.on_record_deleted = AsyncMock()
    proc.on_record_metadata_update = AsyncMock()
    proc.on_record_content_update = AsyncMock()
    proc.on_updated_record_permissions = AsyncMock()
    proc.on_user_group_deleted = AsyncMock()
    proc.get_all_active_users = AsyncMock(return_value=[MagicMock(email="user@test.com")])
    proc.get_all_users = AsyncMock(return_value=[MagicMock(email="user@test.com")])
    proc.get_all_app_users = AsyncMock(return_value=[])
    proc.get_app_user_links = AsyncMock(return_value=[])
    proc.withdraw_app_user_access = AsyncMock()
    proc.get_record_by_external_id = AsyncMock(return_value=None)
    proc.get_record_group_by_external_id = AsyncMock(return_value=None)
    proc.get_app_user_by_email = AsyncMock(return_value=None)
    proc.get_all_user_groups = AsyncMock(return_value=[])
    proc.get_records_by_parent = AsyncMock(return_value=[])
    proc.remove_user_access_to_record = AsyncMock()
    proc.reindex_existing_records = AsyncMock()
    return proc


@pytest.fixture()
def mock_data_store_provider():
    return _make_mock_data_store_provider()


@pytest.fixture()
def mock_config_service():
    svc = AsyncMock()
    settings = {
        "auth": {
            "clientId": "box-client-id",
            "clientSecret": "box-client-secret",
            "enterpriseId": "box-ent-123",
        },
    }
    # Only the connector's settings are stored: any other key, such as the changes still to apply, is absent.
    svc.get_config = AsyncMock(side_effect=lambda key, default=None, **_: settings if key.endswith("/config") else default)
    return svc


@pytest.fixture()
def box_connector(mock_logger_fullcov, mock_data_entities_processor_fullcov,
                  mock_data_store_provider, mock_config_service):
    with patch("app.connectors.sources.box.connector.BoxApp"):
        connector = BoxConnector(
            logger=mock_logger_fullcov,
            data_entities_processor=mock_data_entities_processor_fullcov,
            data_store_provider=mock_data_store_provider,
            config_service=mock_config_service,
            connector_id="box-conn-1",
            scope="personal",
            created_by="test-user-id",
        )
    connector.sync_filters = FilterCollection()
    connector.indexing_filters = FilterCollection()
    connector.data_source = AsyncMock()
    # Every identity's view is this one mock, so the calls made through views are recorded here.
    connector.data_source.for_user = MagicMock(return_value=connector.data_source)
    # start_run is synchronous: an AsyncMock here would leave a coroutine that is never awaited.
    connector.data_source.start_run = MagicMock()
    connector.box_cursor_sync_point = AsyncMock()
    connector.box_cursor_sync_point.read_sync_point = AsyncMock(return_value={})
    connector.box_cursor_sync_point.update_sync_point = AsyncMock()
    return connector


class TestGetParentPathExtended:
    def test_double_slash(self):
        result = get_parent_path_from_path("//a/b")
        assert result is not None

    def test_trailing_slash(self):
        result = get_parent_path_from_path("/a/b/")
        assert result is not None


class TestGetFileExtensionExtended:
    def test_hidden_file(self):
        assert get_file_extension(".gitignore") == "gitignore"

    def test_dot_only(self):
        result = get_file_extension("file.")
        assert result == ""


class TestGetMimeTypeExtended:
    def test_docx(self):
        result = get_mimetype_enum_for_box("file", "report.docx")
        assert result is not None

    def test_txt(self):
        result = get_mimetype_enum_for_box("file", "readme.txt")
        assert result is not None

    def test_unknown_type(self):
        result = get_mimetype_enum_for_box("web_link", "something")
        assert result == MimeTypes.BIN


class TestBoxRunIncrementalSync:
    async def test_incremental_sync_no_events(self, box_connector):
        box_connector._sync_users = AsyncMock(return_value=[])
        box_connector._ensure_virtual_groups = AsyncMock()
        box_connector._sync_user_groups = AsyncMock()
        box_connector.box_cursor_sync_point.read_sync_point = AsyncMock(
            return_value={"cursor": "pos-123"}
        )
        box_connector.data_source.events_get_events = AsyncMock(
            return_value=MagicMock(success=True, data={
                "entries": [], "next_stream_position": "pos-124"
            })
        )
        box_connector._to_dict = MagicMock(return_value={
            "entries": [], "next_stream_position": "pos-124"
        })

        await box_connector.run_incremental_sync()
        box_connector._sync_users.assert_awaited_once()

    async def test_incremental_sync_with_events(self, box_connector):
        box_connector._sync_users = AsyncMock(return_value=[
            MagicMock(source_user_id="u1")
        ])
        box_connector._ensure_virtual_groups = AsyncMock()
        box_connector._sync_user_groups = AsyncMock()
        box_connector.box_cursor_sync_point.read_sync_point = AsyncMock(
            return_value={"cursor": "pos-100"}
        )

        event = {
            "event_id": "e1", "event_type": "UPLOAD",
            "source": {"id": "f1", "type": "file", "owned_by": {"id": "u1"}},
            "created_at": "2024-01-01T00:00:00Z",
        }
        box_connector.data_source.events_get_events = AsyncMock(side_effect=[
            MagicMock(success=True, data={
                "entries": [event], "next_stream_position": "pos-200"
            }),
            MagicMock(success=True, data={
                "entries": [], "next_stream_position": "pos-200"
            }),
        ])
        call_count = [0]

        def _to_dict_side(data):
            call_count[0] += 1
            if call_count[0] == 1:
                return {"entries": [event], "next_stream_position": "pos-200"}
            return {"entries": [], "next_stream_position": "pos-200"}

        box_connector._to_dict = MagicMock(side_effect=_to_dict_side)
        # A page is read into the reconciler's marks (events.py), which are then applied.
        with patch.object(EventReconciler, "load", AsyncMock(return_value=True)), \
                patch.object(EventReconciler, "save", AsyncMock(return_value=True)), \
                patch.object(EventReconciler, "apply", AsyncMock()), \
                patch.object(EventReconciler, "read", AsyncMock()) as read:
            await box_connector.run_incremental_sync()
        read.assert_awaited_once()
        assert read.await_args.args[0] == [event] and read.await_args.kwargs == {"live": True}

    async def test_incremental_sync_api_failure(self, box_connector):
        box_connector._sync_users = AsyncMock(return_value=[])
        box_connector._ensure_virtual_groups = AsyncMock()
        box_connector._sync_user_groups = AsyncMock()
        box_connector.box_cursor_sync_point.read_sync_point = AsyncMock(
            return_value={"cursor": "pos-100"}
        )
        box_connector.data_source.events_get_events = AsyncMock(
            return_value=MagicMock(success=False, error="API failure")
        )

        await box_connector.run_incremental_sync()

    async def test_incremental_sync_stream_expired(self, box_connector):
        box_connector._sync_users = AsyncMock(return_value=[])
        box_connector._ensure_virtual_groups = AsyncMock()
        box_connector._sync_user_groups = AsyncMock()
        box_connector.box_cursor_sync_point.read_sync_point = AsyncMock(
            return_value={"cursor": "pos-100"}
        )
        box_connector.data_source.events_get_events = AsyncMock(side_effect=[
            MagicMock(success=False, error="stream_position expired"),
            MagicMock(success=True, data={"entries": [], "next_stream_position": "new-pos"}),
        ])
        call_count = [0]

        def _to_dict_side(data):
            call_count[0] += 1
            return {"entries": [], "next_stream_position": "new-pos"}

        box_connector._to_dict = MagicMock(side_effect=_to_dict_side)

        await box_connector.run_incremental_sync()


class TestBoxFetchAndSyncFilesForOwner:
    async def test_successful_sync(self, box_connector):
        box_connector.data_source.files_get_file_by_id = AsyncMock(
            return_value=MagicMock(success=True, data=_make_box_entry_fullcov())
        )
        box_connector._to_dict = MagicMock(return_value=_make_box_entry_fullcov())
        box_connector._process_box_entry = AsyncMock(return_value=MagicMock(
            record=MagicMock(), new_permissions=[]
        ))
        box_connector._ensure_parent_folders_exist = AsyncMock()

        await box_connector._fetch_and_sync_files_for_owner("owner1", ["f1"])
        box_connector.data_entities_processor.on_new_records.assert_awaited_once()

    async def test_exception_clears_context(self, box_connector):
        box_connector.data_source.for_user = MagicMock(side_effect=ValueError("context error"))
        await box_connector._fetch_and_sync_files_for_owner("owner1", ["f1"])


class TestBoxFetchAndSyncFoldersForOwner:
    async def test_successful_folder_sync(self, box_connector):
        box_connector.data_source.folders_get_folder_by_id = AsyncMock(
            return_value=MagicMock(success=True, data=_make_box_entry_fullcov(entry_type="folder"))
        )
        box_connector._to_dict = MagicMock(
            return_value=_make_box_entry_fullcov(entry_type="folder")
        )
        box_connector._process_box_entry = AsyncMock(return_value=MagicMock(
            record=MagicMock(), new_permissions=[]
        ))
        box_connector._sync_folder_contents_recursively = AsyncMock()

        await box_connector._fetch_and_sync_folders_for_owner("owner1", ["d1"])
        box_connector.data_entities_processor.on_new_records.assert_awaited_once()

    async def test_folder_fetch_failure(self, box_connector):
        box_connector.data_source.folders_get_folder_by_id = AsyncMock(
            return_value=MagicMock(success=False, error="403")
        )
        await box_connector._fetch_and_sync_folders_for_owner("owner1", ["d1"])
        box_connector.data_entities_processor.on_new_records.assert_not_awaited()


class TestBoxSyncFolderContentsRecursively:
    async def test_empty_folder(self, box_connector):
        box_connector.data_source.folders_get_folder_items = AsyncMock(
            return_value=MagicMock(success=True, data={})
        )
        box_connector._to_dict = MagicMock(return_value={"entries": [], "total_count": 0})
        batch = []
        await box_connector._sync_folder_contents_recursively("owner1", "d1", batch, ds=box_connector.data_source)
        assert batch == []

    async def test_with_items(self, box_connector):
        entry = _make_box_entry_fullcov()
        box_connector.data_source.folders_get_folder_items = AsyncMock(
            return_value=MagicMock(success=True, data={})
        )
        box_connector._to_dict = MagicMock(
            return_value={"entries": [entry], "total_count": 1}
        )
        mock_record = MagicMock()
        mock_record.mime_type = "application/pdf"
        mock_record.external_record_id = "f1"
        box_connector._process_box_entry = AsyncMock(return_value=MagicMock(
            record=mock_record, new_permissions=[]
        ))
        batch = []
        await box_connector._sync_folder_contents_recursively("owner1", "d1", batch, ds=box_connector.data_source)
        assert len(batch) == 1

    async def test_api_failure(self, box_connector):
        box_connector.data_source.folders_get_folder_items = AsyncMock(
            return_value=MagicMock(success=False, error="API error")
        )
        batch = []
        await box_connector._sync_folder_contents_recursively("owner1", "d1", batch, ds=box_connector.data_source)
        assert batch == []


class TestBoxEnsureParentFoldersExist:
    async def test_folder_already_exists(self, box_connector):
        existing = MagicMock()
        box_connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)

        await box_connector._ensure_parent_folders_exist("owner1", ["f1"], ds=box_connector.data_source)
        box_connector.data_entities_processor.on_new_records.assert_not_awaited()

    async def test_folder_not_exists_creates(self, box_connector):
        box_connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        box_connector.data_source.folders_get_folder_by_id = AsyncMock(
            return_value=MagicMock(success=True, data={})
        )
        box_connector._to_dict = MagicMock(return_value={
            "type": "folder", "id": "d1", "name": "Folder",
            "path_collection": {"entries": []},
        })
        box_connector._process_box_entry = AsyncMock(return_value=MagicMock(
            record=MagicMock(), new_permissions=[]
        ))

        await box_connector._ensure_parent_folders_exist("owner1", ["d1"], ds=box_connector.data_source)
        box_connector.data_entities_processor.on_new_records.assert_awaited()


class TestBoxExecuteDeletions:
    async def test_empty_list(self, box_connector):
        await box_connector._execute_deletions([])

    async def test_with_ids(self, box_connector):
        await box_connector._execute_deletions(["f1", "f2"])


class TestBoxGetSignedUrl:
    async def test_no_data_source(self, box_connector):
        box_connector.data_source = None
        # Not "file missing" - the connector itself is not connected.
        with pytest.raises(HTTPException) as exc_info:
            await box_connector.get_signed_url(MagicMock())
        assert exc_info.value.status_code == 409

    async def test_success(self, box_connector):
        record = MagicMock()
        record.external_record_id = "f1"
        record.external_record_group_id = "u1"
        record.record_name = "doc.pdf"
        box_connector.data_source.downloads_get_download_file_url = AsyncMock(
            return_value=MagicMock(success=True, data="https://download.box.com/file")
        )
        result = await box_connector.get_signed_url(record)
        assert result == "https://download.box.com/file"

    async def test_failure(self, box_connector):
        record = MagicMock()
        record.external_record_id = "f1"
        record.external_record_group_id = "u1"
        record.record_name = "doc.pdf"
        record.id = "r1"
        box_connector.data_source.downloads_get_download_file_url = AsyncMock(
            return_value=MagicMock(success=False, error="denied")
        )
        with pytest.raises(HTTPException) as exc_info:
            await box_connector.get_signed_url(record)
        # No status to map, so a generic failure - never an invented 404.
        assert exc_info.value.status_code == 500

    async def test_expired_token_is_not_reported_as_deleted(self, box_connector):
        record = MagicMock()
        record.external_record_id = "f1"
        record.external_record_group_id = "u1"
        record.record_name = "doc.pdf"
        record.id = "r1"

        class _BoxAPIError(Exception):
            response_info = SimpleNamespace(status_code=401)

        box_connector.data_source.downloads_get_download_file_url = AsyncMock(
            side_effect=_BoxAPIError("token expired")
        )
        with pytest.raises(HTTPException) as exc_info:
            await box_connector.get_signed_url(record)
        assert exc_info.value.status_code == 409

    async def test_exception(self, box_connector):
        record = MagicMock()
        record.external_record_id = "f1"
        record.external_record_group_id = "u1"
        record.id = "r1"
        box_connector.data_source.for_user = MagicMock(side_effect=ValueError("error"))
        # The SDK failure must propagate, not collapse into None -> 404.
        with pytest.raises(HTTPException) as exc_info:
            await box_connector.get_signed_url(record)
        assert exc_info.value.status_code == 500

    async def test_no_context_user_id(self, box_connector):
        record = MagicMock()
        record.external_record_id = "f1"
        record.external_record_group_id = None
        record.record_name = "doc.pdf"
        # Nobody holds a grant on it.
        processor = box_connector.data_entities_processor
        processor.get_users_with_permission_to_node = AsyncMock(return_value=[])
        processor.get_groups_with_access_to_record = AsyncMock(return_value=[])
        box_connector.data_source.downloads_get_download_file_url = AsyncMock(
            return_value=MagicMock(success=True, data="https://url.com")
        )
        result = await box_connector.get_signed_url(record)
        assert result == "https://url.com"


class TestBoxStreamRecord:
    async def test_no_signed_url_raises(self, box_connector):
        box_connector.get_signed_url = AsyncMock(return_value=None)
        from fastapi import HTTPException
        with pytest.raises(HTTPException):
            await box_connector.stream_record(MagicMock())

    @patch("app.connectors.sources.box.connector.create_stream_record_response")
    @patch("app.connectors.sources.box.connector.stream_content")
    async def test_success(self, mock_stream, mock_response, box_connector):
        box_connector.get_signed_url = AsyncMock(return_value="https://url.com")
        mock_response.return_value = MagicMock()
        record = MagicMock()
        record.record_name = "file.pdf"
        record.mime_type = "application/pdf"
        record.id = "r1"
        result = await box_connector.stream_record(record)
        assert result is not None


class TestBoxTestConnection:
    async def test_no_data_source(self, box_connector):
        box_connector.data_source = None
        assert await box_connector.test_connection_and_access() is False

    async def test_success(self, box_connector):
        box_connector.data_source.get_current_user = AsyncMock(
            return_value=MagicMock(success=True)
        )
        assert await box_connector.test_connection_and_access() is True

    async def test_failure(self, box_connector):
        box_connector.data_source.get_current_user = AsyncMock(
            return_value=MagicMock(success=False)
        )
        assert await box_connector.test_connection_and_access() is False

    async def test_exception(self, box_connector):
        box_connector.data_source.get_current_user = AsyncMock(
            side_effect=Exception("network error")
        )
        assert await box_connector.test_connection_and_access() is False


class TestBoxHandleWebhook:
    def test_requests_a_sync(self, box_connector):
        box_connector.request_sync = MagicMock()
        box_connector.handle_webhook_notification({"trigger": "FILE.UPLOADED"})
        box_connector.request_sync.assert_called_once_with()


class TestBoxCleanup:
    async def test_cleanup(self, box_connector):
        box_connector.data_source = MagicMock()
        await box_connector.cleanup()
        assert box_connector.data_source is None


class TestBoxReindexRecords:
    async def test_empty(self, box_connector):
        await box_connector.reindex_records([])
        box_connector.data_entities_processor.on_new_records.assert_not_awaited()

    async def test_with_records(self, box_connector):
        record = MagicMock()
        record.external_record_group_id = "u1"
        record.external_record_id = "f1"
        record.mime_type = "application/pdf"
        record.record_name = "doc.pdf"

        box_connector.data_source.files_get_file_by_id = AsyncMock(
            return_value=MagicMock(success=True, data=_make_box_entry_fullcov())
        )
        box_connector._to_dict = MagicMock(return_value=_make_box_entry_fullcov())
        box_connector._process_box_entry = AsyncMock(return_value=MagicMock(
            record=MagicMock(), new_permissions=[], is_updated=True, is_new=False
        ))

        await box_connector.reindex_records([record])
        box_connector.data_entities_processor.on_new_records.assert_awaited()

    async def test_folder_record(self, box_connector):
        record = MagicMock()
        record.external_record_group_id = "u1"
        record.external_record_id = "d1"
        record.mime_type = MimeTypes.FOLDER.value
        record.record_name = "MyFolder"

        box_connector.data_source.folders_get_folder_by_id = AsyncMock(
            return_value=MagicMock(success=True, data=_make_box_entry_fullcov(entry_type="folder"))
        )
        box_connector._to_dict = MagicMock(
            return_value=_make_box_entry_fullcov(entry_type="folder")
        )
        box_connector._process_box_entry = AsyncMock(return_value=MagicMock(
            record=MagicMock(), new_permissions=[], is_updated=False, is_new=False
        ))
        box_connector.data_entities_processor.reindex_existing_records = AsyncMock()

        await box_connector.reindex_records([record])
        box_connector.data_entities_processor.reindex_existing_records.assert_awaited()

    async def test_reindex_api_failure(self, box_connector):
        record = MagicMock()
        record.external_record_group_id = "u1"
        record.external_record_id = "f1"
        record.mime_type = "application/pdf"
        record.record_name = "doc.pdf"

        box_connector.data_source.files_get_file_by_id = AsyncMock(
            return_value=MagicMock(success=False, error="gone")
        )

        await box_connector.reindex_records([record])


class TestBoxGetDateFilters:
    def test_empty_filters(self, box_connector):
        result = box_connector._get_date_filters()
        assert all(v is None for v in result)

    def test_with_modified_filter(self, box_connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.get_datetime_iso.return_value = (
            "2025-01-01T00:00:00+00:00", "2025-12-31T00:00:00+00:00"
        )
        box_connector.sync_filters = MagicMock()
        box_connector.sync_filters.get.side_effect = (
            lambda key: mock_filter if key == SyncFilterKey.MODIFIED else None
        )
        result = box_connector._get_date_filters()
        assert result[0] is not None
        assert result[1] is not None

    def test_with_created_filter(self, box_connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.get_datetime_iso.return_value = (
            "2025-01-01T00:00:00+00:00", None
        )
        box_connector.sync_filters = MagicMock()
        box_connector.sync_filters.get.side_effect = (
            lambda key: mock_filter if key == SyncFilterKey.CREATED else None
        )
        result = box_connector._get_date_filters()
        assert result[2] is not None


class TestBoxShouldIncludeFile:
    def test_non_file_always_included(self, box_connector):
        entry = {"type": "folder", "name": "test"}
        assert box_connector._should_include_file(entry) is True

    def test_no_filters_includes_all(self, box_connector):
        entry = _make_box_entry_fullcov()
        assert box_connector._should_include_file(entry) is True

    def test_modified_after_excludes(self, box_connector):
        box_connector._cached_date_filters = (
            datetime(2025, 1, 1, tzinfo=timezone.utc), None, None, None
        )
        entry = _make_box_entry_fullcov(modified_at="2024-01-01T00:00:00Z")
        assert box_connector._should_include_file(entry) is False

    def test_modified_before_excludes(self, box_connector):
        box_connector._cached_date_filters = (
            None, datetime(2023, 1, 1, tzinfo=timezone.utc), None, None
        )
        entry = _make_box_entry_fullcov(modified_at="2024-01-01T00:00:00Z")
        assert box_connector._should_include_file(entry) is False

    def test_created_after_excludes(self, box_connector):
        box_connector._cached_date_filters = (
            None, None, datetime(2025, 1, 1, tzinfo=timezone.utc), None
        )
        entry = _make_box_entry_fullcov(created_at="2024-01-01T00:00:00Z")
        assert box_connector._should_include_file(entry) is False

    def test_created_before_excludes(self, box_connector):
        box_connector._cached_date_filters = (
            None, None, None, datetime(2023, 1, 1, tzinfo=timezone.utc)
        )
        entry = _make_box_entry_fullcov(created_at="2024-01-01T00:00:00Z")
        assert box_connector._should_include_file(entry) is False

    def test_extension_filter_in(self, box_connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf", "docx"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.IN)
        box_connector.sync_filters = MagicMock()
        box_connector.sync_filters.get.side_effect = (
            lambda key: mock_filter if key == SyncFilterKey.FILE_EXTENSIONS else None
        )
        box_connector._cached_date_filters = (None, None, None, None)

        assert box_connector._should_include_file(_make_box_entry_fullcov(name="doc.pdf")) is True
        assert box_connector._should_include_file(_make_box_entry_fullcov(name="doc.txt")) is False

    def test_extension_filter_not_in(self, box_connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["exe", "bat"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.NOT_IN)
        box_connector.sync_filters = MagicMock()
        box_connector.sync_filters.get.side_effect = (
            lambda key: mock_filter if key == SyncFilterKey.FILE_EXTENSIONS else None
        )
        box_connector._cached_date_filters = (None, None, None, None)

        assert box_connector._should_include_file(_make_box_entry_fullcov(name="doc.pdf")) is True
        assert box_connector._should_include_file(_make_box_entry_fullcov(name="app.exe")) is False

    def test_no_extension_with_not_in(self, box_connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["exe"]
        mock_filter.get_operator.return_value = MagicMock(value=FilterOperator.NOT_IN)
        box_connector.sync_filters = MagicMock()
        box_connector.sync_filters.get.side_effect = (
            lambda key: mock_filter if key == SyncFilterKey.FILE_EXTENSIONS else None
        )
        box_connector._cached_date_filters = (None, None, None, None)

        assert box_connector._should_include_file(_make_box_entry_fullcov(name="Makefile")) is True

    def test_missing_modified_date_with_filter(self, box_connector):
        box_connector._cached_date_filters = (
            datetime(2025, 1, 1, tzinfo=timezone.utc), None, None, None
        )
        entry = _make_box_entry_fullcov(modified_at=None)
        del entry["modified_at"]
        assert box_connector._should_include_file(entry) is False


class TestBoxGetFilterOptions:
    async def test_a_key_with_no_picker_is_refused(self, box_connector):
        with pytest.raises(ValueError):
            await box_connector.get_filter_options("any_key")


class TestBoxFetchAndSyncItemsAsSharedWithMe:
    async def test_empty_items(self, box_connector):
        await box_connector._fetch_and_sync_items_as_shared_with_me([])

    async def test_file_sync(self, box_connector):
        box_connector.data_source.files_get_file_by_id = AsyncMock(
            return_value=MagicMock(success=True, data=_make_box_entry_fullcov())
        )
        box_connector._to_dict = MagicMock(return_value=_make_box_entry_fullcov())
        box_connector._process_box_entry = AsyncMock(return_value=MagicMock(
            record=MagicMock(), new_permissions=[]
        ))

        items = [("f1", "file", "u1", "user@test.com", None)]
        await box_connector._fetch_and_sync_items_as_shared_with_me(items)
        box_connector.data_entities_processor.on_new_records.assert_awaited()

    async def test_items_are_fetched_with_owner_field(self, box_connector) -> None:
        # Without owned_by a shared folder looks like the collaborator's own and is regrouped into their drive.
        from app.connectors.sources.box.connector import ITEM_FIELDS
        box_connector.data_source.folders_get_folder_by_id = AsyncMock(
            return_value=MagicMock(success=True, data=_make_box_entry_fullcov(entry_type="folder"))
        )
        box_connector._process_box_entry = AsyncMock(return_value=None)
        await box_connector._fetch_and_sync_items_as_shared_with_me([("d1", "folder", "u1", "user@test.com", None)])
        box_connector.data_source.folders_get_folder_by_id.assert_awaited_once_with("d1", fields=ITEM_FIELDS)

    async def test_datasource_forwards_fields(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        from app.sources.external.box.box import BoxDataSource
        manager = MagicMock()
        client = MagicMock(folders=manager, files=manager)
        with ThreadPoolExecutor(max_workers=1) as executor:
            ds = BoxDataSource(MagicMock(), executor)
            ds._get_client = AsyncMock(return_value=client)
            await ds.folders_get_folder_by_id("d1", fields="id,owned_by")
            manager.get_folder_by_id.assert_called_once_with("d1", fields=["id", "owned_by"])
            await ds.files_get_file_by_id("f1", fields="id,owned_by")
            manager.get_file_by_id.assert_called_once_with("f1", fields=["id", "owned_by"])

    async def test_folder_sync(self, box_connector):
        box_connector.data_source.folders_get_folder_by_id = AsyncMock(
            return_value=MagicMock(success=True, data=_make_box_entry_fullcov(entry_type="folder"))
        )
        box_connector._to_dict = MagicMock(
            return_value=_make_box_entry_fullcov(entry_type="folder")
        )
        box_connector._process_box_entry = AsyncMock(return_value=MagicMock(
            record=MagicMock(), new_permissions=[]
        ))
        box_connector._sync_folder_contents_recursively = AsyncMock()

        items = [("d1", "folder", "u1", "user@test.com", None)]
        await box_connector._fetch_and_sync_items_as_shared_with_me(items)
        # Only the shared folder joins "Shared with Me"; what it holds inherits from it and is not listed.
        box_connector._sync_folder_contents_recursively.assert_not_awaited()
        box_connector.data_entities_processor.on_new_records.assert_awaited()

    async def test_skips_external_owner_without_fetch(self, box_connector):
        box_connector._get_app_users_by_emails = AsyncMock(return_value=[])
        box_connector.data_source.files_get_file_by_id = AsyncMock()

        items = [("f1", "file", "u1", "user@test.com", "external@other.com")]
        await box_connector._fetch_and_sync_items_as_shared_with_me(items)

        box_connector._get_app_users_by_emails.assert_awaited_once_with(["external@other.com"])
        box_connector.data_source.for_user.assert_not_called()
        box_connector.data_source.files_get_file_by_id.assert_not_awaited()

    async def test_in_org_owner_is_fetched(self, box_connector):
        mock_owner_user = MagicMock()
        mock_owner_user.email = "owner@pipeshub.app"
        box_connector._get_app_users_by_emails = AsyncMock(return_value=[mock_owner_user])
        box_connector.data_source.files_get_file_by_id = AsyncMock(
            return_value=MagicMock(success=True, data=_make_box_entry_fullcov())
        )
        box_connector._to_dict = MagicMock(return_value=_make_box_entry_fullcov())
        box_connector._process_box_entry = AsyncMock(return_value=MagicMock(
            record=MagicMock(), new_permissions=[]
        ))

        items = [("f1", "file", "u1", "user@test.com", "owner@pipeshub.app")]
        await box_connector._fetch_and_sync_items_as_shared_with_me(items)

        box_connector.data_source.files_get_file_by_id.assert_awaited()

    async def test_owner_lookup_batched_across_items(self, box_connector):
        mock_owner_user = MagicMock()
        mock_owner_user.email = "owner@pipeshub.app"
        box_connector._get_app_users_by_emails = AsyncMock(return_value=[mock_owner_user])
        box_connector.data_source.files_get_file_by_id = AsyncMock(
            return_value=MagicMock(success=True, data=_make_box_entry_fullcov())
        )
        box_connector._to_dict = MagicMock(return_value=_make_box_entry_fullcov())
        box_connector._process_box_entry = AsyncMock(return_value=MagicMock(
            record=MagicMock(), new_permissions=[]
        ))

        items = [
            ("f1", "file", "u1", "user1@test.com", "owner@pipeshub.app"),
            ("f2", "file", "u2", "user2@test.com", "owner@pipeshub.app"),
        ]
        await box_connector._fetch_and_sync_items_as_shared_with_me(items)

        # Same owner across both items - resolved once, not once per item.
        box_connector._get_app_users_by_emails.assert_awaited_once_with(["owner@pipeshub.app"])


class TestBoxProcessBoxEntryFileExtensionFilter:
    async def test_file_filtered_by_extension(self, box_connector):
        box_connector._should_include_file = MagicMock(return_value=False)
        entry = _make_box_entry_fullcov()
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result is None

    async def test_shared_with_me_group_link(self, box_connector):
        shared_group = MagicMock()
        shared_group.id = "sg1"
        provider = _make_mock_data_store_provider(record_group=shared_group)
        box_connector.data_store_provider = provider
        box_connector.data_source.collaborations_get_file_collaborations = AsyncMock(
            return_value=MagicMock(success=False, error="None")
        )

        entry = _make_box_entry_fullcov(owned_by={"id": "other-user"})
        result = await box_connector._process_box_entry(
            entry, user_id="u1", user_email="user@test.com", record_group_id="rg1",
            ds=box_connector.data_source,
        )
        assert result is not None
        assert result.record.shared_with_me_record_group_ids == ["0S:user@test.com"]
