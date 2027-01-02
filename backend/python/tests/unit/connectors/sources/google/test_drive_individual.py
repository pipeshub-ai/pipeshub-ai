"""Tests for GoogleDriveIndividualConnector (app/connectors/sources/google/drive/individual/connector.py)."""

import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import (
    Connectors,
    MimeTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.registry.filters import FilterCollection
from app.models.entities import FileRecord, RecordGroupType, RecordType
from app.models.permission import EntityType, Permission

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_logger():
    log = logging.getLogger("test_drive_individual")
    log.setLevel(logging.DEBUG)
    return log


def _make_mock_tx_store(existing_record=None):
    """Create a mock transaction store that returns existing_record on lookup."""
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=existing_record)
    tx.create_record_relation = AsyncMock()
    return tx


def _make_mock_data_store_provider(existing_record=None):
    """Create a DataStoreProvider mock whose transaction() yields a mock tx store."""
    tx = _make_mock_tx_store(existing_record)
    provider = MagicMock()

    @asynccontextmanager
    async def _transaction():
        yield tx

    provider.transaction = _transaction
    provider._tx_store = tx
    return provider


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
    web_view_link="https://drive.google.com/file/d/file-1/view",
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
        "webViewLink": web_view_link,
    }
    if parents is not None:
        meta["parents"] = parents
    return meta


def _make_folder_metadata(folder_id="folder-1", name="My Folder", parents=None):
    return _make_file_metadata(
        file_id=folder_id,
        name=name,
        mime_type=MimeTypes.GOOGLE_DRIVE_FOLDER.value,
        parents=parents,
        head_revision_id=None,
        file_extension=None,
        size=0,
    )


@pytest.fixture
def connector():
    """Create a GoogleDriveIndividualConnector with fully mocked dependencies."""
    with patch(
        "app.connectors.sources.google.drive.individual.connector.GoogleClient"
    ), patch(
        "app.connectors.sources.google.drive.individual.connector.SyncPoint"
    ) as MockSyncPoint:
        mock_sync_point = AsyncMock()
        mock_sync_point.read_sync_point = AsyncMock(return_value=None)
        mock_sync_point.update_sync_point = AsyncMock()
        MockSyncPoint.return_value = mock_sync_point

        from app.connectors.sources.google.drive.individual.connector import (
            GoogleDriveIndividualConnector,
        )

        logger = _make_logger()
        dep = AsyncMock()
        dep.org_id = "org-123"
        dep.get_record_by_external_id = AsyncMock(return_value=None)
        dep.on_new_records = AsyncMock()
        dep.on_new_app_users = AsyncMock()
        dep.on_new_record_groups = AsyncMock()
        dep.on_record_deleted = AsyncMock()
        dep.on_record_metadata_update = AsyncMock()
        dep.on_record_content_update = AsyncMock()
        dep.on_updated_record_permissions = AsyncMock()

        ds_provider = _make_mock_data_store_provider()
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={
            "auth": {"oauthConfigId": "oauth-1"},
            "credentials": {
                "access_token": "test-token",
                "refresh_token": "test-refresh",
            }
        })

        conn = GoogleDriveIndividualConnector(
            logger=logger,
            data_entities_processor=dep,
            data_store_provider=ds_provider,
            config_service=config_service,
            connector_id="drive-conn-1",
            scope="personal",
            created_by="test",
        )
        conn.sync_filters = FilterCollection()
        conn.indexing_filters = FilterCollection()
        conn.google_client = MagicMock()
        conn.drive_data_source = AsyncMock()
        conn.config = {"credentials": {"access_token": "t", "refresh_token": "r"}}
        yield conn


# ---------------------------------------------------------------------------
# _process_drive_item
# ---------------------------------------------------------------------------

class TestProcessDriveItem:
    """Tests for individual file processing logic."""

    async def test_returns_none_for_no_file_id(self, connector):
        result = await connector._process_drive_item(
            metadata={"name": "orphan"},
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result is None

    async def test_new_file_returns_record_update(self, connector):
        metadata = _make_file_metadata()
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result is not None
        assert result.is_new is True
        assert result.is_deleted is False
        assert result.record.record_name == "test.txt"
        assert result.record.external_record_id == "file-1"
        assert result.record.record_type == RecordType.FILE
        assert result.record.is_file is True
        assert result.record.mime_type == "text/plain"
        assert result.record.extension == "txt"

    async def test_folder_detected_as_non_file(self, connector):
        metadata = _make_folder_metadata()
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result is not None
        assert result.record.is_file is False

    async def test_existing_record_no_changes(self, connector):
        existing = MagicMock()
        existing.id = "existing-id"
        existing.record_name = "test.txt"
        existing.external_revision_id = "rev-1"
        existing.external_record_group_id = "drive-1"
        existing.parent_external_record_id = None
        existing.version = 0
        existing.indexing_status = ProgressStatus.COMPLETED.value
        existing.extraction_status = ProgressStatus.COMPLETED.value

        connector.data_store_provider = _make_mock_data_store_provider(existing_record=existing)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)

        metadata = _make_file_metadata(parents=None)
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result is not None
        assert result.is_new is False
        assert result.is_updated is False
        # Should preserve indexing status when no content change
        assert result.record.indexing_status == ProgressStatus.COMPLETED.value

    async def test_existing_record_name_changed(self, connector):
        existing = MagicMock()
        existing.id = "existing-id"
        existing.record_name = "old_name.txt"
        existing.external_revision_id = "rev-1"
        existing.external_record_group_id = "drive-1"
        existing.parent_external_record_id = None
        existing.version = 1
        existing.indexing_status = ProgressStatus.COMPLETED.value
        existing.extraction_status = ProgressStatus.COMPLETED.value

        connector.data_store_provider = _make_mock_data_store_provider(existing_record=existing)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)

        metadata = _make_file_metadata(name="new_name.txt")
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result.is_updated is True
        assert result.metadata_changed is True

    async def test_existing_record_content_changed(self, connector):
        existing = MagicMock()
        existing.id = "existing-id"
        existing.record_name = "test.txt"
        existing.external_revision_id = "rev-0"
        existing.external_record_group_id = "drive-1"
        existing.parent_external_record_id = None
        existing.version = 1
        existing.indexing_status = ProgressStatus.COMPLETED.value
        existing.extraction_status = ProgressStatus.COMPLETED.value

        connector.data_store_provider = _make_mock_data_store_provider(existing_record=existing)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)

        metadata = _make_file_metadata(head_revision_id="rev-1")
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result.is_updated is True
        assert result.content_changed is True

    async def test_shared_file_flag(self, connector):
        metadata = _make_file_metadata(shared=True)
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result.record.is_shared is True

    async def test_record_inherits_instead_of_granting_the_owner(self, connector) -> None:
        metadata = _make_file_metadata()
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result.new_permissions == []
        assert result.record.inherit_permissions is True
        assert result.record.rewrite_permissions is True, "a grant stored before the migration is cleared"

    async def test_google_doc_mime_type_detected(self, connector):
        metadata = _make_file_metadata(
            mime_type=MimeTypes.GOOGLE_DOCS.value,
            file_extension=None,
        )
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result.record.mime_type == MimeTypes.GOOGLE_DOCS.value
        assert result.record.is_file is True

    async def test_extension_extracted_from_name_when_not_in_metadata(self, connector):
        metadata = _make_file_metadata(file_extension=None, name="report.pdf")
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result.record.extension == "pdf"

    async def test_parent_set_when_different_from_drive(self, connector):
        metadata = _make_file_metadata(parents=["folder-abc"])
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result.record.parent_external_record_id == "folder-abc"

    async def test_parent_none_when_matches_drive_id(self, connector):
        metadata = _make_file_metadata(parents=["drive-1"])
        result = await connector._process_drive_item(
            metadata=metadata,
            user_id="u1",
            user_email="user@example.com",
            drive_id="drive-1",
        )
        assert result.record.parent_external_record_id is None


# ---------------------------------------------------------------------------
# Date filters
# ---------------------------------------------------------------------------

class TestDateFilters:
    """Tests for _pass_date_filters."""

    def test_folders_always_pass(self, connector):
        metadata = _make_folder_metadata()
        assert connector._pass_date_filters(metadata) is True

    def test_no_filters_configured_passes(self, connector):
        metadata = _make_file_metadata()
        assert connector._pass_date_filters(metadata) is True

    def test_created_filter_rejects_old_file(self, connector):
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso.return_value = ("2025-06-01T00:00:00Z", None)

        connector.sync_filters = MagicMock()
        connector.sync_filters.get.side_effect = lambda key: mock_filter if key.value == "created" else None

        # File created before start date
        metadata = _make_file_metadata(created_time="2025-01-01T00:00:00Z")
        assert connector._pass_date_filters(metadata) is False

    def test_modified_filter_passes_recent_file(self, connector):
        mock_filter = MagicMock()
        mock_filter.get_datetime_iso.return_value = ("2025-01-01T00:00:00Z", None)

        connector.sync_filters = MagicMock()
        connector.sync_filters.get.side_effect = lambda key: mock_filter if key.value == "modified" else None

        metadata = _make_file_metadata(modified_time="2025-06-15T00:00:00Z")
        assert connector._pass_date_filters(metadata) is True


# ---------------------------------------------------------------------------
# Extension filters
# ---------------------------------------------------------------------------

class TestExtensionFilters:
    """Tests for _pass_extension_filter."""

    def test_folders_always_pass(self, connector):
        metadata = _make_folder_metadata()
        assert connector._pass_extension_filter(metadata) is True

    def test_no_filter_passes_everything(self, connector):
        metadata = _make_file_metadata()
        assert connector._pass_extension_filter(metadata) is True

    def test_in_filter_allows_matching_extension(self, connector):
        from app.connectors.core.registry.filters import FilterOperator

        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["txt", "pdf"]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.IN
        mock_filter.get_operator.return_value = mock_operator

        connector.sync_filters = MagicMock()
        connector.sync_filters.get.return_value = mock_filter

        metadata = _make_file_metadata(file_extension="txt")
        assert connector._pass_extension_filter(metadata) is True

    def test_in_filter_rejects_non_matching_extension(self, connector):
        from app.connectors.core.registry.filters import FilterOperator

        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = ["pdf"]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.IN
        mock_filter.get_operator.return_value = mock_operator

        connector.sync_filters = MagicMock()
        connector.sync_filters.get.return_value = mock_filter

        metadata = _make_file_metadata(file_extension="docx")
        assert connector._pass_extension_filter(metadata) is False

    def test_google_doc_mime_type_filter_in(self, connector):
        from app.connectors.core.registry.filters import FilterOperator

        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.value = [MimeTypes.GOOGLE_DOCS.value]
        mock_operator = MagicMock()
        mock_operator.value = FilterOperator.IN
        mock_filter.get_operator.return_value = mock_operator

        connector.sync_filters = MagicMock()
        connector.sync_filters.get.return_value = mock_filter

        metadata = _make_file_metadata(mime_type=MimeTypes.GOOGLE_DOCS.value, file_extension=None)
        assert connector._pass_extension_filter(metadata) is True


# ---------------------------------------------------------------------------
# _parse_datetime
# ---------------------------------------------------------------------------

class TestParseDatetime:
    """Tests for _parse_datetime utility method."""

    def test_none_returns_none(self, connector):
        assert connector._parse_datetime(None) is None

    def test_iso_string_returns_epoch_ms(self, connector):
        result = connector._parse_datetime("2025-01-01T00:00:00Z")
        assert isinstance(result, int)
        assert result > 0

    def test_invalid_string_returns_none(self, connector):
        assert connector._parse_datetime("not-a-date") is None


# ---------------------------------------------------------------------------
# _handle_record_updates
# ---------------------------------------------------------------------------

class TestHandleRecordUpdates:
    """Tests for _handle_record_updates routing."""

    async def test_deleted_record(self, connector):
        from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate

        existing = MagicMock()
        existing.id = "existing-id"
        existing.record_name = "test.txt"
        connector.data_store_provider = _make_mock_data_store_provider(existing_record=existing)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)

        update = RecordUpdate(
            record=None,
            is_new=False,
            is_updated=False,
            is_deleted=True,
            metadata_changed=False,
            content_changed=False,
            permissions_changed=False,
            external_record_id="file-1",
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_deleted.assert_called_once_with(
            record_id="existing-id"
        )

    async def test_deleted_record_untracked_is_noop(self, connector):
        """A delete for an external id we never synced should be a no-op."""
        from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate

        update = RecordUpdate(
            record=None,
            is_new=False,
            is_updated=False,
            is_deleted=True,
            metadata_changed=False,
            content_changed=False,
            permissions_changed=False,
            external_record_id="never-synced",
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_deleted.assert_not_called()

    async def test_metadata_update(self, connector):
        from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate

        mock_record = MagicMock()
        mock_record.record_name = "updated.txt"

        update = RecordUpdate(
            record=mock_record,
            is_new=False,
            is_updated=True,
            is_deleted=False,
            metadata_changed=True,
            content_changed=False,
            permissions_changed=False,
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_metadata_update.assert_called_once()

    async def test_content_update(self, connector):
        from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate

        mock_record = MagicMock()

        update = RecordUpdate(
            record=mock_record,
            is_new=False,
            is_updated=True,
            is_deleted=False,
            metadata_changed=False,
            content_changed=True,
            permissions_changed=False,
        )
        await connector._handle_record_updates(update)
        connector.data_entities_processor.on_record_content_update.assert_called_once()


# ---------------------------------------------------------------------------
# Full sync workflow
# ---------------------------------------------------------------------------

class TestFullSync:
    """Tests for full sync flow."""

    async def test_full_sync_processes_files(self, connector):
        # Mock drive_data_source methods
        connector.drive_data_source.changes_get_start_page_token = AsyncMock(
            return_value={"startPageToken": "token-123"}
        )
        connector.drive_data_source.files_list = AsyncMock(return_value={
            "files": [_make_file_metadata()],
            # No nextPageToken = single page
        })

        with patch.object(connector, "_get_fresh_datasource", new_callable=AsyncMock):
            await connector._perform_full_sync(
                sync_point_key="personal_drive",
                org_id="org-123",
                user_id="u1",
                user_email="user@example.com",
                drive_id="drive-1",
            )

        # Should have processed records
        connector.data_entities_processor.on_new_records.assert_called()
        # Should have saved sync point
        connector.drive_delta_sync_point.update_sync_point.assert_called()

    async def test_full_sync_handles_empty_response(self, connector):
        connector.drive_data_source.changes_get_start_page_token = AsyncMock(
            return_value={"startPageToken": "token-123"}
        )
        connector.drive_data_source.files_list = AsyncMock(return_value={"files": []})

        with patch.object(connector, "_get_fresh_datasource", new_callable=AsyncMock):
            await connector._perform_full_sync(
                sync_point_key="personal_drive",
                org_id="org-123",
                user_id="u1",
                user_email="user@example.com",
                drive_id="drive-1",
            )

        # on_new_records should not be called since no files
        connector.data_entities_processor.on_new_records.assert_not_called()


# ---------------------------------------------------------------------------
# Incremental sync workflow
# ---------------------------------------------------------------------------

class TestIncrementalSync:
    """Tests for incremental (changes API) sync flow."""

    async def test_incremental_sync_processes_changes(self, connector):
        connector.drive_data_source.changes_list = AsyncMock(return_value={
            "changes": [
                {"file": _make_file_metadata(file_id="changed-1")},
            ],
            "newStartPageToken": "new-token-456",
        })

        with patch.object(connector, "_get_fresh_datasource", new_callable=AsyncMock):
            await connector._perform_incremental_sync(
                sync_point_key="personal_drive",
                org_id="org-123",
                user_id="u1",
                user_email="user@example.com",
                page_token="old-token-123",
                drive_id="drive-1",
            )

        connector.data_entities_processor.on_new_records.assert_called()

    async def test_incremental_sync_handles_deletions(self, connector):
        existing = MagicMock()
        existing.id = "existing-id"
        existing.record_name = "deleted-file-1"
        connector.data_store_provider = _make_mock_data_store_provider(existing_record=existing)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)

        connector.drive_data_source.changes_list = AsyncMock(return_value={
            "changes": [
                {"removed": True, "fileId": "deleted-file-1"},
            ],
            "newStartPageToken": "new-token",
        })

        with patch.object(connector, "_get_fresh_datasource", new_callable=AsyncMock):
            await connector._perform_incremental_sync(
                sync_point_key="personal_drive",
                org_id="org-123",
                user_id="u1",
                user_email="user@example.com",
                page_token="old-token",
                drive_id="drive-1",
            )

        connector.data_entities_processor.on_record_deleted.assert_called_once_with(
            record_id="existing-id"
        )

    async def test_incremental_sync_updates_sync_point(self, connector):
        connector.drive_data_source.changes_list = AsyncMock(return_value={
            "changes": [],
            "newStartPageToken": "updated-token-789",
        })

        with patch.object(connector, "_get_fresh_datasource", new_callable=AsyncMock):
            await connector._perform_incremental_sync(
                sync_point_key="personal_drive",
                org_id="org-123",
                user_id="u1",
                user_email="user@example.com",
                page_token="old-token",
                drive_id="drive-1",
            )

        connector.drive_delta_sync_point.update_sync_point.assert_called_with(
            "personal_drive",
            {"pageToken": "updated-token-789"},
        )


# ---------------------------------------------------------------------------
# run_sync
# ---------------------------------------------------------------------------

class TestRunSync:
    """Tests for the main run_sync orchestration."""

    async def test_run_sync_orchestrates_flow(self, connector):
        with patch.object(connector, "_get_fresh_datasource", new_callable=AsyncMock), \
             patch(
                 "app.connectors.sources.google.drive.individual.connector.load_connector_filters",
                 new_callable=AsyncMock,
                 return_value=(FilterCollection(), FilterCollection()),
             ), \
             patch(
                 "app.connectors.sources.google.drive.individual.connector.refresh_google_datasource_credentials",
                 new_callable=AsyncMock,
             ):
            connector.drive_data_source.about_get = AsyncMock(return_value={
                "user": {
                    "displayName": "Test User",
                    "emailAddress": "user@example.com",
                    "permissionId": "perm-1",
                },
                "storageQuota": {},
            })
            connector.drive_data_source.files_get = AsyncMock(return_value={"id": "root-drive-id"})
            connector.drive_data_source.changes_get_start_page_token = AsyncMock(
                return_value={"startPageToken": "start-token"}
            )
            connector.drive_data_source.files_list = AsyncMock(return_value={"files": []})

            # Mock sync point to return None (no existing sync, triggers full sync)
            connector.drive_delta_sync_point.read_sync_point = AsyncMock(return_value=None)

            # A listing that is not a drive list makes the run incomplete, so the mock lists none.

            connector.drive_data_source.drives_list = AsyncMock(return_value={"drives": []})

            await connector.run_sync()

            # Should create user
            connector.data_entities_processor.on_new_app_users.assert_called_once()
            # Should create record group
            connector.data_entities_processor.on_new_record_groups.assert_called_once()


# ---------------------------------------------------------------------------
# test_connection_and_access
# ---------------------------------------------------------------------------

class TestConnectionTest:
    """Tests for test_connection_and_access."""

    async def test_returns_true_when_drive_names_the_account(self, connector) -> None:
        connector.google_client.get_client.return_value = MagicMock()
        connector._get_fresh_datasource = AsyncMock()
        connector.drive_data_source.about_get = AsyncMock(
            return_value={"user": {"emailAddress": "me@example.com"}}
        )
        result = await connector.test_connection_and_access()
        assert result is True
        connector.drive_data_source.about_get.assert_awaited_once()

    async def test_returns_false_when_google_rejects_the_token(self, connector) -> None:
        connector.google_client.get_client.return_value = MagicMock()
        connector._get_fresh_datasource = AsyncMock(
            side_effect=Exception("invalid_grant: Token has been expired or revoked.")
        )
        result = await connector.test_connection_and_access()
        assert result is False

    async def test_returns_false_when_drive_returns_no_account(self, connector) -> None:
        connector.google_client.get_client.return_value = MagicMock()
        connector._get_fresh_datasource = AsyncMock()
        connector.drive_data_source.about_get = AsyncMock(return_value={})
        result = await connector.test_connection_and_access()
        assert result is False

    async def test_returns_false_when_data_source_not_initialized(self, connector):
        connector.drive_data_source = None
        result = await connector.test_connection_and_access()
        assert result is False

    async def test_returns_false_when_client_is_none(self, connector):
        connector.google_client.get_client.return_value = None
        result = await connector.test_connection_and_access()
        assert result is False


# ---------------------------------------------------------------------------
# Batch processing in full sync
# ---------------------------------------------------------------------------

class TestBatchProcessing:
    """Tests for batch processing during full sync."""

    async def test_batch_flushed_at_batch_size(self, connector):
        connector.batch_size = 2

        files = [
            _make_file_metadata(file_id=f"file-{i}", name=f"file{i}.txt")
            for i in range(5)
        ]

        connector.drive_data_source.changes_get_start_page_token = AsyncMock(
            return_value={"startPageToken": "token-1"}
        )
        connector.drive_data_source.files_list = AsyncMock(return_value={
            "files": files,
        })

        with patch.object(connector, "_get_fresh_datasource", new_callable=AsyncMock):
            await connector._perform_full_sync(
                sync_point_key="test",
                org_id="org-123",
                user_id="u1",
                user_email="user@example.com",
                drive_id="drive-1",
            )

        # With batch_size=2 and 5 files: 2 full batches + 1 remainder
        assert connector.data_entities_processor.on_new_records.call_count == 3


class TestDriveItemPeople:
    async def test_my_drive_file_carries_owner_and_last_modifier_and_no_author(self, connector) -> None:
        metadata = _make_file_metadata()
        metadata["owners"] = [{"displayName": "Alice", "emailAddress": "alice@example.com", "permissionId": "p-alice", "me": True}]
        metadata["lastModifyingUser"] = {"displayName": "Bob", "emailAddress": "bob@example.com", "permissionId": "p-bob"}

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        record = result.record
        assert [o.source_id for o in record.owners] == ["p-alice"]
        # Drive has no creator field and ownership can move: the owner is not the author.
        assert record.authored_by is None
        assert record.last_modified_by is not None
        assert record.last_modified_by.source_id == "p-bob"
        assert record.created_by is None


class TestPersonalDriveSharedWith:
    """Personal Drive reads sharing from its own listing and links who a file was shared with directly."""

    @staticmethod
    def _shared_file(**extra) -> dict:
        metadata = _make_file_metadata(parents=["folder-1"])
        metadata["owners"] = [{"displayName": "Alice", "emailAddress": "alice@example.com", "permissionId": "p-alice"}]
        metadata["ownedByMe"] = True
        metadata["permissions"] = [
            {"id": "p-alice", "type": "user", "role": "owner", "emailAddress": "alice@example.com"},
            {"id": "p-bob", "type": "user", "role": "writer", "emailAddress": "bob@example.com"},
        ]
        metadata.update(extra)
        return metadata

    @staticmethod
    def _parent(grants: list[dict]) -> tuple[Callable[..., Awaitable[dict]], list[str]]:
        calls: list[str] = []

        async def files_get(**params: object) -> dict:
            calls.append(params["fileId"])
            return {"id": params["fileId"], "permissions": grants}

        return files_get, calls

    async def test_a_file_shared_with_one_person_names_them(self, connector) -> None:
        connector.drive_data_source.files_get, _ = self._parent(
            [{"id": "p-alice", "type": "user", "role": "owner", "emailAddress": "alice@example.com"}]
        )

        result = await connector._process_drive_item(
            metadata=self._shared_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert [(p.source_id, p.email) for p in result.record.shared_with] == [("p-bob", "bob@example.com")]

    async def test_a_listing_without_permissions_leaves_shared_with_unknown(self, connector) -> None:
        metadata = self._shared_file()
        metadata.pop("permissions")

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result.record.shared_with is None

    async def test_parent_sharing_is_read_once_per_folder(self, connector) -> None:
        connector.drive_data_source.files_get, calls = self._parent([])

        for file_id in ("file-1", "file-2"):
            await connector._process_drive_item(
                metadata=self._shared_file(id=file_id), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
            )

        assert calls == ["folder-1"]

    async def test_an_unchanged_existing_file_stays_in_the_batched_write_with_its_shares(self, connector) -> None:
        """The batched write rewrites the record's people edges, so a share change needs no metadata update."""
        connector.drive_data_source.files_get, _ = self._parent([])
        existing = MagicMock()
        existing.id = "existing-id"
        existing.record_name = "test.txt"
        existing.external_revision_id = "rev-1"
        existing.external_record_group_id = "drive-1"
        existing.parent_external_record_id = "folder-1"
        existing.version = 0
        existing.indexing_status = ProgressStatus.COMPLETED.value
        existing.extraction_status = ProgressStatus.COMPLETED.value
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)

        result = await connector._process_drive_item(
            metadata=self._shared_file(), user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result.is_updated is False
        assert [p.email for p in result.record.shared_with] == ["bob@example.com"]

    async def test_a_file_this_user_does_not_own_leaves_shared_with_unknown(self, connector) -> None:
        connector.drive_data_source.files_get, calls = self._parent([])

        result = await connector._process_drive_item(
            metadata=self._shared_file(ownedByMe=False), user_id="u1", user_email="bob@example.com", drive_id="drive-1"
        )

        assert result.record.shared_with is None
        assert calls == []

    async def test_hidden_owner_email_is_filled(self, connector) -> None:
        connector.drive_data_source.files_get, _ = self._parent([])
        metadata = self._shared_file(owners=[{"displayName": "test", "permissionId": "p-alice"}])

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="drive-1"
        )

        assert result.record.owners[0].email == "alice@example.com"


class TestPersonalSharedDriveItemSharedWith:
    """A shared-drive item synced by the personal connector reads its own list, with which grants were made on it."""

    @staticmethod
    def _item(*, can_share: bool = True) -> dict:
        metadata = _make_file_metadata(parents=["sd-1"])
        metadata["driveId"] = "sd-1"
        metadata["capabilities"] = {"canShare": can_share}
        return metadata

    async def test_a_last_modifier_with_no_address_anywhere_keeps_the_stored_one(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "p-ext", "type": "user", "role": "writer",
             "permissionDetails": [{"permissionType": "file", "inherited": True}]},
        ]})
        metadata = self._item()
        metadata["lastModifyingUser"] = {"displayName": "Ext", "permissionId": "p-ext"}

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="sd-1"
        )

        assert result.record.last_modified_by is None
        assert "LAST_MODIFIED_BY" in result.record.people_unknown

    async def test_on_a_reindex_a_failed_sharing_read_leaves_the_shares_unknown_and_keeps_the_item(
        self, connector, caplog
    ) -> None:
        """Sharing is optional to a reindex: a changed revision must still be written."""
        from googleapiclient.errors import HttpError

        connector.drive_data_source.permissions_list = AsyncMock(side_effect=HttpError(MagicMock(status=503), b"busy"))
        connector._sync_ledger = MagicMock()

        result = await connector._process_drive_item(
            metadata=self._item(), user_id="u1", user_email="alice@example.com", drive_id="sd-1",
            sharing_optional=True,
        )

        assert result is not None and result.record.shared_with is None
        connector._sync_ledger.fail_item.assert_not_called()
        logged = " ".join(str(c.args[0]) for c in connector.logger.info.call_args_list) if isinstance(
            connector.logger, MagicMock) else caplog.text
        assert "HTTP 503" in logged and "busy" not in logged

    async def test_a_reindex_reads_items_with_sharing_optional(self, connector) -> None:
        connector._get_fresh_datasource = AsyncMock()
        connector.drive_data_source.files_get = AsyncMock(return_value=self._item())
        connector._process_drive_item = AsyncMock(return_value=None)
        record = MagicMock(id="rec-1", external_record_id="file-1", external_record_group_id="sd-1")

        await connector._check_and_fetch_updated_record("org-1", record, "u1", "alice@example.com")

        assert connector._process_drive_item.await_args.kwargs["sharing_optional"] is True

    async def test_an_owner_address_the_items_list_carries_is_filled_in(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "p-own", "type": "user", "role": "owner", "emailAddress": "own@ext.test",
             "permissionDetails": [{"permissionType": "file", "inherited": True}]},
        ]})
        metadata = self._item()
        metadata["owners"] = [{"displayName": "Own", "permissionId": "p-own"}]

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="sd-1"
        )

        assert [o.email for o in result.record.owners] == ["own@ext.test"]
        assert "OWNED_BY" not in result.record.people_unknown

    async def test_an_editor_who_cannot_share_still_reads_the_items_list(self, connector) -> None:
        """A Content manager reads sharing even where the drive keeps sharing folders to Managers."""
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "p-bob", "type": "user", "role": "writer", "emailAddress": "bob@example.com",
             "permissionDetails": [{"permissionType": "file", "inherited": False}]},
        ]})
        metadata = self._item(can_share=False)
        metadata["capabilities"]["canEdit"] = True

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="sd-1"
        )

        assert [p.email for p in result.record.shared_with] == ["bob@example.com"]

    async def test_a_403_with_no_known_reason_fails_the_item(self, connector) -> None:
        from googleapiclient.errors import HttpError

        connector.drive_data_source.permissions_list = AsyncMock(side_effect=HttpError(MagicMock(status=403), b"forbidden"))
        connector._sync_ledger = MagicMock()

        result = await connector._process_drive_item(
            metadata=self._item(), user_id="u1", user_email="alice@example.com", drive_id="sd-1"
        )

        assert result is None
        connector._sync_ledger.fail_item.assert_called_once_with("file-1")

    async def test_a_reader_who_cannot_share_spends_no_call_and_leaves_shares_unknown(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock()

        result = await connector._process_drive_item(
            metadata=self._item(can_share=False), user_id="u1", user_email="alice@example.com", drive_id="sd-1"
        )

        connector.drive_data_source.permissions_list.assert_not_awaited()
        assert result.record.shared_with is None

    async def test_a_refused_read_keeps_the_shares_and_the_file_still_syncs(self, connector) -> None:
        from googleapiclient.errors import HttpError

        connector.drive_data_source.permissions_list = AsyncMock(side_effect=HttpError(MagicMock(status=404), b"gone"))

        result = await connector._process_drive_item(
            metadata=self._item(), user_id="u1", user_email="alice@example.com", drive_id="sd-1"
        )

        assert result is not None
        assert result.record.shared_with is None

    async def test_a_transient_read_fails_the_item_so_it_is_read_again(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(side_effect=TimeoutError("read timed out"))
        connector._sync_ledger = MagicMock()

        result = await connector._process_drive_item(
            metadata=self._item(), user_id="u1", user_email="alice@example.com", drive_id="sd-1"
        )

        assert result is None
        connector._sync_ledger.fail_item.assert_called_once_with("file-1")

    async def test_the_last_modifier_email_drive_hid_is_filled_from_the_items_list(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "p-ext", "type": "user", "role": "writer", "emailAddress": "ext@other.test",
             "permissionDetails": [{"permissionType": "file", "inherited": False}]},
        ]})
        metadata = self._item()
        metadata["lastModifyingUser"] = {"displayName": "Ext", "permissionId": "p-ext"}

        result = await connector._process_drive_item(
            metadata=metadata, user_id="u1", user_email="alice@example.com", drive_id="sd-1"
        )

        assert result.record.last_modified_by is not None
        assert result.record.last_modified_by.email == "ext@other.test"

    async def test_a_direct_grant_is_shared_with_and_a_member_grant_is_not(self, connector) -> None:
        async def permissions_list(**params: object) -> dict:
            return {"permissions": [
                {"id": "p-bob", "type": "user", "role": "writer", "emailAddress": "bob@example.com",
                 "permissionDetails": [{"permissionType": "file", "inherited": False}]},
                {"id": "p-cat", "type": "user", "role": "reader", "emailAddress": "cat@example.com",
                 "permissionDetails": [{"permissionType": "member", "inherited": True}]},
            ]}

        connector.drive_data_source.permissions_list = permissions_list

        result = await connector._process_drive_item(
            metadata=self._item(), user_id="u1", user_email="alice@example.com", drive_id="sd-1"
        )

        assert [p.email for p in result.record.shared_with] == ["bob@example.com"]

    async def test_a_list_without_details_leaves_shared_with_unknown(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": [
            {"id": "p-bob", "type": "user", "role": "writer", "emailAddress": "bob@example.com"},
        ]})

        result = await connector._process_drive_item(
            metadata=self._item(), user_id="u1", user_email="alice@example.com", drive_id="sd-1"
        )

        assert result.record.shared_with is None

    async def test_an_unreadable_list_leaves_shared_with_unknown(self, connector) -> None:
        connector.drive_data_source.permissions_list = AsyncMock(return_value={"permissions": []})

        result = await connector._process_drive_item(
            metadata=self._item(), user_id="u1", user_email="alice@example.com", drive_id="sd-1"
        )

        assert result.record.shared_with is None


def test_personal_listing_asks_for_permissions() -> None:
    from app.connectors.sources.google.common import drive_file_fields as fields

    for mask in (fields.DRIVE_PERSONAL_SYNC_FILE_RESOURCE_FIELDS, fields.DRIVE_PERSONAL_SYNC_FILES_LIST_FIELDS,
                 fields.DRIVE_PERSONAL_SYNC_CHANGES_LIST_FIELDS):
        assert "permissions(id, type, role, emailAddress, displayName, deleted, view)" in mask


async def test_a_reindex_reads_folder_sharing_afresh(connector) -> None:
    connector._parent_grant_cache = {"folder-1": []}

    await connector.reindex_records([])

    assert connector._parent_grant_cache == {}
