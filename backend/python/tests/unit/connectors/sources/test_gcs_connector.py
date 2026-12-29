"""Tests for Google Cloud Storage connector."""

import asyncio
import logging
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest
from fastapi import HTTPException

from app.models.entities import Record
from app.config.constants.arangodb import Connectors, MimeTypes, OriginTypes
from app.connectors.sources.google_cloud_storage.connector import (
    GCSConnector,
    GCSDataSourceEntitiesProcessor,
    _gcs_bucket_source_timestamps_ms_from_api_buckets,
    get_file_extension,
    get_folder_path_segments_from_key,
    get_mimetype_for_gcs,
    get_parent_path_for_gcs,
    get_parent_path_from_key,
    get_parent_weburl_for_gcs,
    parse_parent_external_id,
)
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.connectors.core.registry.folder_scope import AwaitsItsMarker, listed_record_ids, marker_may_follow
from app.models.entities import RecordType
from contextlib import asynccontextmanager
from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.registry.filters import (
    FilterCollection,
    IndexingFilterKey,
    SyncFilterKey,
)
from app.models.entities import FileRecord, RecordGroupType, User
from app.utils.logger import log_record_fields
from tests.support.log_capture import logged_line


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
@pytest.fixture()
def mock_logger():
    return logging.getLogger("test.gcs")


@pytest.fixture()
def mock_data_entities_processor():
    from app.models.entities import AppMetadata
    
    proc = MagicMock()
    proc.org_id = "org-gcs-1"
    proc.on_new_app_users = AsyncMock()
    proc.on_new_record_groups = AsyncMock()
    proc.on_new_records = AsyncMock()
    proc.get_records_in_record_group = AsyncMock(return_value=[])
    proc.on_record_deleted = AsyncMock()
    proc.get_all_active_users = AsyncMock(return_value=[])
    proc.get_record_by_external_id = AsyncMock(return_value=None)
    proc.get_record_by_external_revision_id = AsyncMock(return_value=None)
    proc.delete_parent_child_edge_to_record = AsyncMock(return_value=0)
    proc.get_app_by_id = AsyncMock(return_value=AppMetadata(
        connector_id="gcs-conn-1",
        name="GCS Connector",
        type="google_cloud_storage",
        app_group="STORAGE",
        scope="PERSONAL",
        created_by="user-1",
        created_at_timestamp=1234567890,
        updated_at_timestamp=1234567890,
    ))
    proc.get_user_by_user_id = AsyncMock(
        return_value=User(
            email="user@test.com",
            source_user_id="src-1",
            org_id="org-gcs-1",
            full_name="Test User",
            title="Title",
        )
    )
    return proc


@pytest.fixture()
def mock_data_store_provider():
    provider = MagicMock()
    mock_tx = MagicMock()
    mock_tx.get_record_by_external_id = AsyncMock(return_value=None)
    mock_tx.get_record_by_external_revision_id = AsyncMock(return_value=None)
    mock_tx.get_user_by_user_id = AsyncMock(return_value={"email": "user@test.com"})
    mock_tx.ensure_team_app_edge = AsyncMock()
    mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
    mock_tx.__aexit__ = AsyncMock(return_value=None)
    provider.transaction.return_value = mock_tx
    return provider


@pytest.fixture()
def mock_config_service():
    svc = AsyncMock()
    svc.get_config = AsyncMock(return_value={
        "auth": {"serviceAccountJson": '{"type":"service_account","project_id":"test"}'},
        "scope": "TEAM",
    })
    return svc


@pytest.fixture()
def gcs_connector(mock_logger, mock_data_entities_processor,
                  mock_data_store_provider, mock_config_service):
    with patch("app.connectors.sources.google_cloud_storage.connector.GCSApp"):
        connector = GCSConnector(
            logger=mock_logger,
            data_entities_processor=mock_data_entities_processor,
            data_store_provider=mock_data_store_provider,
            config_service=mock_config_service,
            connector_id="gcs-conn-1",
            scope="personal",
            created_by="test-user-id",
        )
    return connector


def _make_response(success=True, data=None, error=None, status_code=None):
    r = MagicMock()
    r.success = success
    r.data = data
    r.error = error
    r.status_code = status_code
    return r


# ===========================================================================
# Helper functions
# ===========================================================================
class TestGCSHelpers:
    def test_get_file_extension_normal(self):
        assert get_file_extension("report.pdf") == "pdf"

    def test_get_file_extension_none(self):
        assert get_file_extension("README") is None

    def test_get_file_extension_compound(self):
        assert get_file_extension("archive.tar.gz") == "gz"

    def test_get_parent_path_nested(self):
        assert get_parent_path_from_key("a/b/c/file.txt") == "a/b/c"

    def test_get_parent_path_root(self):
        assert get_parent_path_from_key("file.txt") is None

    def test_get_parent_path_empty(self):
        assert get_parent_path_from_key("") is None

    def test_get_parent_path_trailing_slash(self):
        assert get_parent_path_from_key("a/b/c/") == "a/b"

    def test_folder_segments_nested(self):
        assert get_folder_path_segments_from_key("a/b/c/file.txt") == ["a", "a/b", "a/b/c"]

    def test_folder_segments_root(self):
        assert get_folder_path_segments_from_key("file.txt") == []

    def test_folder_segments_empty(self):
        assert get_folder_path_segments_from_key("") == []

    def test_mimetype_folder(self):
        assert get_mimetype_for_gcs("folder/", is_folder=True) == MimeTypes.FOLDER.value

    def test_mimetype_pdf(self):
        assert get_mimetype_for_gcs("report.pdf") == MimeTypes.PDF.value

    def test_mimetype_unknown(self):
        assert get_mimetype_for_gcs("data.xyz999") == MimeTypes.BIN.value

    def test_parse_parent_with_path(self):
        bucket, path = parse_parent_external_id("mybucket/path/to/dir")
        assert bucket == "mybucket"
        assert path == "path/to/dir/"

    def test_parse_parent_bucket_only(self):
        bucket, path = parse_parent_external_id("mybucket")
        assert bucket == "mybucket"
        assert path is None

    def test_get_parent_weburl_with_path(self):
        url = get_parent_weburl_for_gcs("mybucket/folder/")
        assert "console.cloud.google.com/storage/browser" in url

    def test_get_parent_weburl_bucket_only(self):
        url = get_parent_weburl_for_gcs("mybucket")
        assert "console.cloud.google.com/storage/browser/mybucket" in url

    def test_get_parent_path_for_gcs_with_path(self):
        result = get_parent_path_for_gcs("bucket/folder")
        assert result == "folder/"

    def test_get_parent_path_for_gcs_bucket_only(self):
        assert get_parent_path_for_gcs("bucket") is None


# ===========================================================================
# GCSDataSourceEntitiesProcessor
# ===========================================================================
class TestGCSEntitiesProcessor:
    def test_constructor(self, mock_logger, mock_data_store_provider, mock_config_service):
        proc = GCSDataSourceEntitiesProcessor(
            logger=mock_logger, data_store_provider=mock_data_store_provider,
            config_service=mock_config_service,
        )
        assert proc is not None


# ===========================================================================
# GCSConnector Init
# ===========================================================================
class TestGCSConnectorInit:
    def test_constructor(self, gcs_connector):
        assert gcs_connector.connector_id == "gcs-conn-1"
        assert gcs_connector.data_source is None
        assert gcs_connector.filter_key == "gcs"

    @patch("app.connectors.sources.google_cloud_storage.connector.GCSClient.build_from_services", new_callable=AsyncMock)
    @patch("app.connectors.sources.google_cloud_storage.connector.GCSDataSource")
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_init_success(self, mock_filters, mock_ds_cls, mock_build, gcs_connector):
        mock_client = MagicMock()
        mock_client.get_project_id.return_value = "test-project"
        mock_build.return_value = mock_client
        mock_ds_cls.return_value = MagicMock()
        mock_filters.return_value = (MagicMock(), MagicMock())
        result = await gcs_connector.init()
        assert result is True
        assert gcs_connector.project_id == "test-project"

    async def test_init_fails_no_config(self, gcs_connector):
        gcs_connector.config_service.get_config = AsyncMock(return_value=None)
        assert await gcs_connector.init() is False

    async def test_init_fails_no_service_account(self, gcs_connector):
        gcs_connector.config_service.get_config = AsyncMock(return_value={"auth": {}})
        assert await gcs_connector.init() is False

    @patch("app.connectors.sources.google_cloud_storage.connector.GCSClient.build_from_services", new_callable=AsyncMock)
    async def test_init_fails_client_error(self, mock_build, gcs_connector):
        mock_build.side_effect = Exception("Auth failed")
        assert await gcs_connector.init() is False


# ===========================================================================
# URL generation
# ===========================================================================
class TestGCSWebUrls:
    def test_generate_web_url(self, gcs_connector):
        url = gcs_connector._generate_web_url("mybucket", "path/file.txt")
        assert "console.cloud.google.com/storage/browser/mybucket" in url

    def test_generate_parent_web_url(self, gcs_connector):
        url = gcs_connector._generate_parent_web_url("mybucket/folder")
        assert "mybucket" in url


# ===========================================================================
# Date filters
# ===========================================================================
class TestGCSDateFilters:
    def test_get_date_filters_empty(self, gcs_connector):
        from app.connectors.core.registry.filters import FilterCollection
        gcs_connector.sync_filters = FilterCollection()
        ma, mb, ca, cb = gcs_connector._get_date_filters()
        assert all(x is None for x in (ma, mb, ca, cb))

    def test_pass_date_filters_folder(self, gcs_connector):
        assert gcs_connector._pass_date_filters({"Key": "folder/"}, 100, None, None, None) is True

    def test_pass_date_filters_no_filters(self, gcs_connector):
        assert gcs_connector._pass_date_filters({"Key": "file.txt"}, None, None, None, None) is True

    def test_pass_date_filters_no_last_modified(self, gcs_connector):
        assert gcs_connector._pass_date_filters({"Key": "file.txt"}, 100, None, None, None) is True

    def test_pass_date_filters_modified_after_pass(self, gcs_connector):
        obj = {"Key": "file.txt", "LastModified": "2024-06-01T12:00:00Z"}
        assert gcs_connector._pass_date_filters(obj, 1000, None, None, None) is True

    def test_pass_date_filters_modified_after_fail(self, gcs_connector):
        obj = {"Key": "file.txt", "LastModified": "2024-01-01T00:00:00Z"}
        future_ms = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        assert gcs_connector._pass_date_filters(obj, future_ms, None, None, None) is False

    def test_pass_date_filters_modified_before_fail(self, gcs_connector):
        obj = {"Key": "file.txt", "LastModified": "2024-06-01T12:00:00Z"}
        past_ms = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        assert gcs_connector._pass_date_filters(obj, None, past_ms, None, None) is False

    def test_pass_date_filters_created_after_fail(self, gcs_connector):
        obj = {"Key": "file.txt", "LastModified": "2024-06-01T12:00:00Z", "TimeCreated": "2024-01-01T00:00:00Z"}
        future_ms = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        assert gcs_connector._pass_date_filters(obj, None, None, future_ms, None) is False

    def test_pass_date_filters_created_before_fail(self, gcs_connector):
        obj = {"Key": "file.txt", "LastModified": "2024-06-01T12:00:00Z", "TimeCreated": "2024-06-01T00:00:00Z"}
        past_ms = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        assert gcs_connector._pass_date_filters(obj, None, None, None, past_ms) is False

    def test_pass_date_filters_invalid_iso(self, gcs_connector):
        obj = {"Key": "file.txt", "LastModified": "not-a-date"}
        assert gcs_connector._pass_date_filters(obj, 100, None, None, None) is True

    def test_pass_date_filters_non_string_last_modified(self, gcs_connector):
        obj = {"Key": "file.txt", "LastModified": 12345}
        assert gcs_connector._pass_date_filters(obj, 100, None, None, None) is True


# ===========================================================================
# Run sync
# ===========================================================================
class TestGCSRunSync:
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_run_sync_not_initialized(self, mock_filters, gcs_connector):
        from app.connectors.core.registry.filters import FilterCollection
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        gcs_connector.data_source = None
        with pytest.raises(ConnectionError):
            await gcs_connector.run_sync()

    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_run_sync_with_configured_bucket(self, mock_filters, gcs_connector):
        from app.connectors.core.registry.filters import FilterCollection
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        gcs_connector.data_source = MagicMock()
        gcs_connector.bucket_name = "mybucket"
        gcs_connector._create_record_groups_for_buckets = AsyncMock()
        gcs_connector._sync_bucket = AsyncMock()
        await gcs_connector.run_sync()
        gcs_connector._sync_bucket.assert_awaited_once_with("mybucket")

    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_run_sync_list_buckets(self, mock_filters, gcs_connector):
        from app.connectors.core.registry.filters import FilterCollection
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        gcs_connector.data_source = MagicMock()
        gcs_connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {"Buckets": [{"name": "b1"}, {"name": "b2"}]})
        )
        gcs_connector._create_record_groups_for_buckets = AsyncMock()
        gcs_connector._sync_bucket = AsyncMock()
        await gcs_connector.run_sync()
        assert gcs_connector._sync_bucket.await_count == 2

    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_run_sync_list_buckets_fails(self, mock_filters, gcs_connector):
        from app.connectors.core.registry.filters import FilterCollection
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        gcs_connector.data_source = MagicMock()
        gcs_connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(False, error="Access denied", status_code=403)
        )
        gcs_connector.notify = AsyncMock()
        with pytest.raises(ConnectionError, match="Forbidden"):
            await gcs_connector.run_sync()
        gcs_connector.notify.assert_awaited_once()

    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_run_sync_no_buckets_found(self, mock_filters, gcs_connector):
        from app.connectors.core.registry.filters import FilterCollection
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        gcs_connector.data_source = MagicMock()
        gcs_connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {"Buckets": []})
        )
        await gcs_connector.run_sync()


# ===========================================================================
# GCS bucket timestamps from list_buckets
# ===========================================================================
class TestGcsBucketSourceTimestampsFromApiBuckets:
    def test_parses_time_created_and_updated(self):
        rows = [
            {
                "name": "my-bucket",
                "time_created": "2020-06-01T12:00:00+00:00",
                "updated": "2021-06-01T12:00:00+00:00",
            }
        ]
        m = _gcs_bucket_source_timestamps_ms_from_api_buckets(rows, {"my-bucket"})
        c, u = m["my-bucket"]
        assert c is not None and u is not None
        assert c < u

    def test_only_time_created_fills_updated(self):
        rows = [{"name": "b", "time_created": "2020-01-01T00:00:00+00:00", "updated": None}]
        m = _gcs_bucket_source_timestamps_ms_from_api_buckets(rows, {"b"})
        c, u = m["b"]
        assert c == u


# ===========================================================================
# Record groups for buckets
# ===========================================================================
class TestGCSRecordGroupsForBuckets:
    async def test_create_record_groups_empty(self, gcs_connector):
        await gcs_connector._create_record_groups_for_buckets([])

    async def test_create_record_groups_sets_source_timestamps_and_web_url(self, gcs_connector):
        gcs_connector.scope = ConnectorScope.TEAM.value
        ts_c = 1_700_000_000_000
        ts_u = 1_700_000_001_000
        await gcs_connector._create_record_groups_for_buckets(
            ["bucket1"], {"bucket1": (ts_c, ts_u)}
        )
        call = gcs_connector.data_entities_processor.on_new_record_groups.call_args[0][0]
        rg, _perms = call[0]
        assert rg.source_created_at == ts_c
        assert rg.source_updated_at == ts_u
        assert rg.web_url == get_parent_weburl_for_gcs("bucket1")

    async def test_create_record_groups_team_scope(self, gcs_connector):
        gcs_connector.scope = ConnectorScope.TEAM.value
        await gcs_connector._create_record_groups_for_buckets(["bucket1"])
        gcs_connector.data_entities_processor.on_new_record_groups.assert_awaited()

    async def test_create_record_groups_personal_scope_with_creator(self, gcs_connector, mock_data_store_provider):
        gcs_connector.scope = ConnectorScope.PERSONAL.value
        gcs_connector.created_by = "user-1"
        await gcs_connector._create_record_groups_for_buckets(["bucket1"])
        gcs_connector.data_entities_processor.on_new_record_groups.assert_awaited()

    async def test_create_record_groups_retry_on_lock(self, gcs_connector):
        gcs_connector.scope = ConnectorScope.TEAM.value
        gcs_connector.data_entities_processor.on_new_record_groups = AsyncMock(
            side_effect=[Exception("timeout waiting to lock"), None]
        )
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await gcs_connector._create_record_groups_for_buckets(["bucket1"])


# ===========================================================================
# Full sync coverage
# ===========================================================================
class TestGCSFullSyncCoverage:
    @pytest.fixture()
    def listing_connector(self, gcs_connector: GCSConnector) -> GCSConnector:
        gcs_connector.data_source = MagicMock()
        gcs_connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {"Buckets": [{"name": "b1"}, {"name": "b2"}]})
        )
        gcs_connector._create_record_groups_for_buckets = AsyncMock()
        gcs_connector._sync_bucket = AsyncMock()
        return gcs_connector

    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_full_sync_with_no_errors_reports_complete(self, mock_filters, listing_connector) -> None:
        from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        await listing_connector.run_sync()
        coverage = listing_connector.full_sync_coverage()
        assert isinstance(coverage, FullSyncCoverage)
        assert coverage.complete is True

    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_run_sync_resets_the_incomplete_flag(self, mock_filters, listing_connector) -> None:
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        listing_connector._sync_incomplete = True
        await listing_connector.run_sync()
        assert listing_connector.full_sync_coverage().complete is True

    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_bucket_that_raises_makes_the_sync_incomplete(self, mock_filters, listing_connector) -> None:
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        listing_connector._sync_bucket = AsyncMock(side_effect=[RuntimeError("boom"), None])
        await listing_connector.run_sync()
        assert listing_connector._sync_bucket.await_count == 2
        assert listing_connector.full_sync_coverage().complete is False

    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_a_failed_bucket_list_makes_the_sync_incomplete(self, mock_filters, listing_connector) -> None:
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        listing_connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(False, error="Access denied")
        )
        listing_connector.notify = AsyncMock()
        with pytest.raises(ConnectionError):
            await listing_connector.run_sync()
        assert listing_connector.full_sync_coverage().complete is False

    async def test_a_bucket_group_lock_timeout_that_recovers_keeps_the_sync_complete(self, gcs_connector) -> None:
        gcs_connector.scope = ConnectorScope.TEAM.value
        gcs_connector.data_entities_processor.on_new_record_groups = AsyncMock(
            side_effect=[Exception("timeout waiting to lock"), None]
        )
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await gcs_connector._create_record_groups_for_buckets(["b"])
        assert gcs_connector._sync_incomplete is False

    async def test_a_bucket_group_that_cannot_be_saved_makes_the_sync_incomplete(self, gcs_connector) -> None:
        gcs_connector.scope = ConnectorScope.TEAM.value
        gcs_connector.data_entities_processor.on_new_record_groups = AsyncMock(side_effect=RuntimeError("boom"))
        await gcs_connector._create_record_groups_for_buckets(["b"])
        assert gcs_connector._sync_incomplete is True

    @staticmethod
    def _list_one_object(connector: GCSConnector, key: str) -> None:
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(return_value=_make_response(True, {
            "Contents": [{"Key": key, "LastModified": "2025-06-01T00:00:00Z", "Size": 1}],
            "IsTruncated": False,
        }))
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        connector._ensure_parent_folders_exist = AsyncMock()
        connector._process_records_with_retry = AsyncMock()

    async def _sync_prefix(self, connector: GCSConnector, recorded: dict[str, str]) -> bool:
        from app.connectors.core.registry.folder_scope import FolderScope

        _, complete = await connector._sync_bucket_prefix("b", "", FolderScope(), recorded, [])
        return complete

    async def test_a_stored_object_that_fails_keeps_its_record(self, gcs_connector) -> None:
        self._list_one_object(gcs_connector, "k.txt")
        gcs_connector._process_gcs_object = AsyncMock(return_value=(None, []))
        gcs_connector.data_entities_processor.note_kept_records = MagicMock()

        assert await self._sync_prefix(gcs_connector, {"b/k.txt": "rec-1"}) is True
        assert gcs_connector._sync_incomplete is False
        gcs_connector.data_entities_processor.note_kept_records.assert_called_once_with("gcs-conn-1", ["rec-1"])

    async def test_a_stored_object_that_raises_keeps_its_record(self, gcs_connector) -> None:
        self._list_one_object(gcs_connector, "k.txt")
        gcs_connector._process_gcs_object = AsyncMock(side_effect=RuntimeError("boom"))
        gcs_connector.data_entities_processor.note_kept_records = MagicMock()

        await self._sync_prefix(gcs_connector, {"b/k.txt": "rec-1"})
        assert gcs_connector._sync_incomplete is False
        gcs_connector.data_entities_processor.note_kept_records.assert_called_once_with("gcs-conn-1", ["rec-1"])

    @pytest.mark.parametrize("failure", [(None, []), RuntimeError("boom")], ids=["fails", "raises"])
    async def test_a_folder_marker_that_fails_keeps_the_record_of_its_folder(self, gcs_connector, failure) -> None:
        # The marker "d/" is stored as the folder "b/d", not under its raw key.
        self._list_one_object(gcs_connector, "d/")
        if isinstance(failure, Exception):
            gcs_connector._process_gcs_object = AsyncMock(side_effect=failure)
        else:
            gcs_connector._process_gcs_object = AsyncMock(return_value=failure)
        gcs_connector.data_entities_processor.note_kept_records = MagicMock()

        await self._sync_prefix(gcs_connector, {"b/d": "rec-1"})
        gcs_connector.data_entities_processor.note_kept_records.assert_called_once_with("gcs-conn-1", ["rec-1"])

    @pytest.mark.parametrize("outcome", ["fails", "raises", "saved"])
    async def test_a_marker_keeps_the_record_stored_under_its_raw_key(
            self, gcs_connector, outcome) -> None:
        from app.connectors.core.registry.folder_scope import FolderScope

        self._list_one_object(gcs_connector, "d/")
        result = {"fails": (None, []), "saved": (MagicMock(), [])}.get(outcome)
        gcs_connector._process_gcs_object = AsyncMock(
            side_effect=RuntimeError("boom") if outcome == "raises" else None, return_value=result)
        gcs_connector.data_entities_processor.note_kept_records = MagicMock()

        if outcome == "saved":
            async def found_its_legacy_record(obj: dict, bucket_name: str) -> tuple:
                gcs_connector._legacy_markers_found.add("b/d/")
                return result
            gcs_connector._process_gcs_object = AsyncMock(side_effect=found_its_legacy_record)

        listed, _ = await gcs_connector._sync_bucket_prefix("b", "", FolderScope(), {"b/d/": "rec-legacy"}, [])

        # Saved, the record moves off the ID or, in the trash, stays there and must not be purged.
        assert "b/d/" in listed
        # Not converted, the ID stays this marker's: a later folder of this run must not take it.
        assert ("b/d/" in gcs_connector._failed_legacy_ids) is (outcome != "saved")
        # Kept for the full sync's unlink pass too, not only the bucket's removal pass.
        kept = gcs_connector.data_entities_processor.note_kept_records
        if outcome == "saved":
            kept.assert_not_called()
        else:
            kept.assert_called_once_with("gcs-conn-1", ["rec-legacy"])

    async def test_a_marker_does_not_keep_the_folder_an_empty_segment_implied(self, gcs_connector) -> None:
        # "bucket/d/" was the folder of "d//x.txt", deleted since; the marker "d/" is its folder "b/d".
        from app.connectors.core.registry.folder_scope import FolderScope

        self._list_one_object(gcs_connector, "d/")
        gcs_connector._process_gcs_object = AsyncMock(return_value=(MagicMock(), []))
        gcs_connector.data_entities_processor.note_kept_records = MagicMock()

        listed, _ = await gcs_connector._sync_bucket_prefix(
            "b", "", FolderScope(), {"b/d": "rec-d", "b/d/": "rec-empty-segment"}, [])

        assert "b/d" in listed and "b/d/" not in listed

    async def test_a_new_object_that_fails_leaves_the_sync_complete(self, gcs_connector) -> None:
        self._list_one_object(gcs_connector, "k.txt")
        gcs_connector._process_gcs_object = AsyncMock(return_value=(None, []))
        gcs_connector.data_entities_processor.note_kept_records = MagicMock()

        await self._sync_prefix(gcs_connector, {})
        assert gcs_connector._sync_incomplete is False
        gcs_connector.data_entities_processor.note_kept_records.assert_not_called()

    async def test_an_object_whose_folder_write_raises_makes_the_sync_incomplete(self, gcs_connector) -> None:
        self._list_one_object(gcs_connector, "d/k.txt")
        gcs_connector._ensure_parent_folders_exist = AsyncMock(side_effect=RuntimeError("boom"))
        gcs_connector._process_gcs_object = AsyncMock(return_value=(MagicMock(), []))

        await self._sync_prefix(gcs_connector, {})
        assert gcs_connector._sync_incomplete is True

    async def test_a_batch_that_fails_to_save_mid_listing_makes_the_sync_incomplete(self, gcs_connector) -> None:
        self._list_one_object(gcs_connector, "k.txt")
        gcs_connector.batch_size = 1
        gcs_connector._process_gcs_object = AsyncMock(return_value=(MagicMock(), []))
        gcs_connector._process_records_with_retry = AsyncMock(side_effect=RuntimeError("boom"))

        # The unsaved batch is retried after the listing, and that failure is raised.
        with pytest.raises(RuntimeError, match="boom"):
            await self._sync_prefix(gcs_connector, {"b/k.txt": "rec-1"})
        assert gcs_connector._sync_incomplete is True


# ===========================================================================
# Process records with retry
# ===========================================================================
class TestGCSProcessRecordsRetry:
    async def test_success_first_try(self, gcs_connector):
        await gcs_connector._process_records_with_retry([(MagicMock(), [])])
        gcs_connector.data_entities_processor.on_new_records.assert_awaited_once()

    async def test_retry_on_lock_timeout(self, gcs_connector):
        gcs_connector.data_entities_processor.on_new_records = AsyncMock(
            side_effect=[Exception("timeout waiting to lock"), None]
        )
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await gcs_connector._process_records_with_retry([(MagicMock(), [])])

    async def test_raises_on_non_lock_error(self, gcs_connector):
        gcs_connector.data_entities_processor.on_new_records = AsyncMock(
            side_effect=Exception("Some other error")
        )
        with pytest.raises(Exception, match="Some other error"):
            await gcs_connector._process_records_with_retry([(MagicMock(), [])])

    async def test_a_moved_record_is_saved_as_a_move(self, gcs_connector) -> None:
        """on_new_records finds no record at the new key, so the stored content
        would stay at the old path."""
        gcs_connector.data_entities_processor.on_records_moved = AsyncMock()
        gcs_connector.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value={})
        moved = MagicMock(id="r1", external_record_id="bucket/new/a.txt")
        new = MagicMock(id="r2", external_record_id="bucket/b.txt")
        gcs_connector._moved_record_ids = {"r1": "bucket/old/a.txt"}

        await gcs_connector._process_records_with_retry([(moved, ["p1"]), (new, [])])

        gcs_connector.data_entities_processor.on_records_moved.assert_awaited_once_with(
            [("bucket/old/a.txt", moved, ["p1"])]
        )
        gcs_connector.data_entities_processor.on_new_records.assert_awaited_once_with([(new, [])])

    async def test_a_batch_of_moves_only_saves_no_new_records(self, gcs_connector) -> None:
        gcs_connector.data_entities_processor.on_records_moved = AsyncMock()
        gcs_connector.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value={})
        moved = MagicMock(id="r1", external_record_id="bucket/new/a.txt")
        gcs_connector._moved_record_ids = {"r1": "bucket/old/a.txt"}

        await gcs_connector._process_records_with_retry([(moved, [])])

        gcs_connector.data_entities_processor.on_records_moved.assert_awaited_once()
        gcs_connector.data_entities_processor.on_new_records.assert_not_awaited()

    async def test_a_retry_after_its_moves_were_saved_does_not_move_the_record_that_took_an_old_id(
            self, gcs_connector) -> None:
        # "d/" left "bucket/d/" for "bucket/d" and "d//" took "bucket/d/"; then a write timed out.
        processor = gcs_connector.data_entities_processor
        moved = MagicMock(id="legacy", external_record_id="bucket/d")
        nested = MagicMock(id="nested", external_record_id="bucket/d/")
        gcs_connector._moved_record_ids = {"legacy": "bucket/d/"}
        holders = [{"bucket/d/": MagicMock(id="legacy")}, {"bucket/d/": MagicMock(id="nested")}]
        processor.get_records_by_external_ids = AsyncMock(side_effect=holders)
        processor.on_records_moved = AsyncMock()
        processor.on_new_records = AsyncMock(side_effect=[Exception("timeout waiting to lock"), None])

        with patch("asyncio.sleep", new_callable=AsyncMock):
            await gcs_connector._process_records_with_retry([(moved, []), (nested, [])])

        processor.on_records_moved.assert_awaited_once_with([("bucket/d/", moved, [])])
        assert processor.on_new_records.await_args_list[-1].args == ([(moved, []), (nested, [])],)


# ===========================================================================
# App users
# ===========================================================================
class TestGCSAppUsers:
    def test_get_app_users(self, gcs_connector):
        from app.models.entities import User
        users = [
            User(email="a@test.com", full_name="Alice", is_active=True, org_id="org-1"),
            User(email="", full_name="NoEmail", is_active=True),
        ]
        app_users = gcs_connector.get_app_users(users)
        assert len(app_users) == 1
        assert app_users[0].email == "a@test.com"

# =============================================================================
# Merged from test_gcs_connector_full_coverage.py
# =============================================================================

def _make_response(success=True, data=None, error=None, status_code=None):
    r = MagicMock()
    r.success = success
    r.data = data
    r.error = error
    r.status_code = status_code
    return r


def _make_mock_tx_store(existing_record=None, existing_revision_record=None, user=None):
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=existing_record)
    tx.get_record_by_external_revision_id = AsyncMock(return_value=existing_revision_record)
    tx.get_user_by_id = AsyncMock(return_value=user or {"email": "user@test.com"})
    tx.get_user_by_user_id = AsyncMock(return_value=user or {"email": "user@test.com"})
    tx.delete_parent_child_edge_to_record = AsyncMock(return_value=0)
    return tx


def _make_mock_data_store_provider(existing_record=None, existing_revision_record=None, user=None):
    tx = _make_mock_tx_store(existing_record, existing_revision_record, user)
    provider = MagicMock()

    @asynccontextmanager
    async def _transaction():
        yield tx

    provider.transaction = _transaction
    provider._tx_store = tx
    return provider


@pytest.fixture()
def mock_logger_fullcov():
    return logging.getLogger("test.gcs95")


@pytest.fixture()
def mock_data_entities_processor_fullcov():
    proc = MagicMock()
    proc.org_id = "org-gcs-95"
    proc.on_new_app_users = AsyncMock()
    proc.on_new_record_groups = AsyncMock()
    proc.on_new_records = AsyncMock()
    proc.get_records_in_record_group = AsyncMock(return_value=[])
    proc.on_record_deleted = AsyncMock()
    proc.get_all_active_users = AsyncMock(return_value=[])
    proc.reindex_existing_records = AsyncMock()
    proc.initialize = AsyncMock()
    proc.get_record_by_external_id = AsyncMock(return_value=None)
    proc.get_record_by_external_revision_id = AsyncMock(return_value=None)
    proc.delete_parent_child_edge_to_record = AsyncMock(return_value=0)
    proc.get_user_by_user_id = AsyncMock(
        return_value=User(
            email="user@test.com",
            source_user_id="src-1",
            org_id="org-gcs-95",
            full_name="Test User",
            title="Title",
        )
    )
    return proc


@pytest.fixture()
def mock_data_store_provider_fullcov():
    return _make_mock_data_store_provider()


@pytest.fixture()
def mock_config_service_fullcov():
    svc = AsyncMock()
    svc.get_config = AsyncMock(return_value={
        "auth": {"serviceAccountJson": '{"type":"service_account","project_id":"test"}'},
        "scope": "TEAM",
        "created_by": "user-creator-1",
    })
    return svc


@pytest.fixture()
def connector(mock_logger_fullcov, mock_data_entities_processor_fullcov, mock_data_store_provider_fullcov, mock_config_service_fullcov):
    with patch("app.connectors.sources.google_cloud_storage.connector.GCSApp"):
        c = GCSConnector(
            logger=mock_logger_fullcov,
            data_entities_processor=mock_data_entities_processor_fullcov,
            data_store_provider=mock_data_store_provider_fullcov,
            config_service=mock_config_service_fullcov,
            connector_id="gcs-95-1",
            scope="personal",
            created_by="test-user-id",
        )
    return c


class TestHelpers95:
    def test_get_file_extension_single_dot_only(self):
        assert get_file_extension("file.") == ""

    def test_get_parent_path_trailing_slash(self):
        assert get_parent_path_from_key("a/b/c/") == "a/b"

    def test_get_folder_segments_single_part_only(self):
        assert get_folder_path_segments_from_key("single") == []

    def test_get_folder_segments_leading_trailing(self):
        assert get_folder_path_segments_from_key("/a/b/") == ["a"]

    @patch(
        "app.connectors.sources.google_cloud_storage.connector.mimetypes.guess_type",
        return_value=("application/zip", None),
    )
    def test_get_mimetype_known_and_in_enum(self, _mock_guess):
        result = get_mimetype_for_gcs("test.zip")
        assert result == "application/zip"

    def test_parse_parent_deep(self):
        bucket, path = parse_parent_external_id("b/a/b/c")
        assert bucket == "b"
        assert path == "a/b/c/"

    def test_get_parent_weburl_for_gcs_no_path(self):
        url = get_parent_weburl_for_gcs("bucket-only")
        assert "bucket-only" in url
        assert url.endswith("bucket-only")

    def test_get_parent_path_for_gcs_with_no_trailing(self):
        result = get_parent_path_for_gcs("bucket/subdir")
        assert result == "subdir/"

    def test_get_parent_path_for_gcs_no_slash(self):
        result = get_parent_path_for_gcs("bucketonly")
        assert result is None


class TestGCSDataSourceEntitiesProcessor95:
    def test_create_placeholder_parent_record_file_type(self, mock_logger_fullcov, mock_data_store_provider_fullcov, mock_config_service_fullcov):
        proc = GCSDataSourceEntitiesProcessor(
            logger=mock_logger_fullcov,
            data_store_provider=mock_data_store_provider_fullcov,
            config_service=mock_config_service_fullcov,
        )
        child_record = MagicMock(spec=FileRecord)
        child_record.connector_name = "GCS"
        child_record.connector_id = "c1"
        child_record.origin = "CONNECTOR"
        child_record.record_group_type = "BUCKET"
        child_record.external_record_group_id = "mybucket"

        with patch.object(
            proc.__class__.__bases__[0],
            "_create_placeholder_parent_record",
            return_value=FileRecord(
                id="placeholder-id",
                record_name="parent",
                record_type=RecordType.FILE,
                external_record_id="mybucket/folder",
                version=0,
                origin="CONNECTOR",
                connector_name="GCS",
                connector_id="c1",
                source_created_at=0,
                source_updated_at=0,
                is_file=False,
            ),
        ):
            result = proc._create_placeholder_parent_record(
                "mybucket/folder", RecordType.FILE, child_record
            )
            assert isinstance(result, FileRecord)
            assert result.is_internal is True
            assert result.hide_weburl is True
            assert "mybucket" in (result.weburl or "")

    def test_forwards_record_group_kwargs_to_base(
        self, mock_logger_fullcov, mock_data_store_provider_fullcov, mock_config_service_fullcov
    ):
        proc = GCSDataSourceEntitiesProcessor(
            logger=mock_logger_fullcov,
            data_store_provider=mock_data_store_provider_fullcov,
            config_service=mock_config_service_fullcov,
        )
        proc.org_id = "org-1"
        child = MagicMock()
        child.connector_name = "GCS"
        child.connector_id = "c1"
        child.org_id = "org-1"

        result = proc._create_placeholder_parent_record(
            "mybucket/folder",
            RecordType.FILE,
            child,
            record_name="folder",
            record_group_type=RecordGroupType.BUCKET.value,
            external_record_group_id="mybucket",
        )
        assert isinstance(result, FileRecord)
        assert result.record_name == "folder"
        assert result.record_group_type == RecordGroupType.BUCKET.value
        assert result.external_record_group_id == "mybucket"
        assert result.is_internal is True
        assert result.hide_weburl is True
        parsed = urlparse(result.weburl)
        assert parsed.scheme == "https"
        assert parsed.hostname == "console.cloud.google.com"
        assert result.path == "folder/"

    def test_create_placeholder_non_file_type(self, mock_logger_fullcov, mock_data_store_provider_fullcov, mock_config_service_fullcov):
        proc = GCSDataSourceEntitiesProcessor(
            logger=mock_logger_fullcov,
            data_store_provider=mock_data_store_provider_fullcov,
            config_service=mock_config_service_fullcov,
        )
        child_record = MagicMock()
        base_record = MagicMock()
        with patch.object(
            proc.__class__.__bases__[0],
            "_create_placeholder_parent_record",
            return_value=base_record,
        ):
            result = proc._create_placeholder_parent_record(
                "mybucket", RecordType.DRIVE, child_record
            )
            assert result is base_record


class TestInit95:
    @pytest.mark.asyncio
    async def test_init_success(self, connector):
        with patch(
            "app.connectors.sources.google_cloud_storage.connector.GCSClient.build_from_services",
            new_callable=AsyncMock,
        ) as mock_build, patch(
            "app.connectors.sources.google_cloud_storage.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(FilterCollection(), FilterCollection()),
        ):
            mock_client = MagicMock()
            mock_client.get_project_id.return_value = "test-project"
            mock_build.return_value = mock_client
            result = await connector.init()
            assert result is True
            assert connector.project_id == "test-project"

    @pytest.mark.asyncio
    async def test_init_client_exception(self, connector):
        with patch(
            "app.connectors.sources.google_cloud_storage.connector.GCSClient.build_from_services",
            new_callable=AsyncMock,
            side_effect=Exception("Auth failed"),
        ):
            result = await connector.init()
            assert result is False

    @pytest.mark.asyncio
    async def test_init_scope_from_config(self, connector):
        connector.config_service.get_config = AsyncMock(return_value={
            "auth": {"serviceAccountJson": '{"type":"service_account"}'},
            "scope": "TEAM",
        })
        with patch(
            "app.connectors.sources.google_cloud_storage.connector.GCSClient.build_from_services",
            new_callable=AsyncMock,
        ) as mock_build, patch(
            "app.connectors.sources.google_cloud_storage.connector.load_connector_filters",
            new_callable=AsyncMock,
            return_value=(FilterCollection(), FilterCollection()),
        ):
            mock_build.return_value = MagicMock()
            await connector.init()
            assert connector.scope == ConnectorScope.PERSONAL.value


class TestRunSync95:
    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_selected_buckets_from_filter(self, mock_filters, connector):
        bucket_filter = MagicMock()
        bucket_filter.value = ["filtered-bucket"]
        sync_filters = MagicMock()
        sync_filters.get.return_value = bucket_filter
        mock_filters.return_value = (sync_filters, FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = None
        connector._create_record_groups_for_buckets = AsyncMock()
        connector._sync_bucket = AsyncMock()
        await connector.run_sync()
        connector._sync_bucket.assert_awaited_once_with("filtered-bucket")

    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_list_buckets_no_buckets_data(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = None
        connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {"Buckets": []})
        )
        connector._create_record_groups_for_buckets = AsyncMock()
        connector._sync_bucket = AsyncMock()
        await connector.run_sync()
        connector._sync_bucket.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_list_buckets_no_buckets_key(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = None
        connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {})
        )
        await connector.run_sync()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_list_buckets_failure(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = None
        connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(False, error="denied")
        )
        connector.notify = AsyncMock()
        with pytest.raises(ConnectionError):
            await connector.run_sync()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_skip_none_bucket(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = None
        connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {"Buckets": [{"name": None}, {"name": "real-bucket"}]})
        )
        connector._create_record_groups_for_buckets = AsyncMock()
        connector._sync_bucket = AsyncMock()
        await connector.run_sync()
        connector._sync_bucket.assert_awaited_once_with("real-bucket")

    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_sync_bucket_exception_continues(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = "err-bucket"
        connector._create_record_groups_for_buckets = AsyncMock()
        connector._sync_bucket = AsyncMock(side_effect=Exception("sync err"))
        connector.notify = AsyncMock()
        with pytest.raises(RuntimeError, match=r"err-bucket \(Exception\)"):
            await connector.run_sync()


class TestCreateRecordGroupsForBuckets95:
    @pytest.mark.asyncio
    async def test_personal_scope_with_creator(self, connector):
        connector.scope = ConnectorScope.PERSONAL.value
        connector.created_by = "user-1"
        connector.data_store_provider = _make_mock_data_store_provider(user={"email": "owner@test.com"})
        await connector._create_record_groups_for_buckets(["b1"])
        connector.data_entities_processor.on_new_record_groups.assert_awaited()

    @pytest.mark.asyncio
    async def test_personal_scope_no_creator_email(self, connector):
        connector.scope = ConnectorScope.PERSONAL.value
        connector.created_by = "user-1"
        connector.data_store_provider = _make_mock_data_store_provider(user={"email": None})
        await connector._create_record_groups_for_buckets(["b1"])

    @pytest.mark.asyncio
    async def test_personal_scope_user_lookup_fails(self, connector):
        connector.scope = ConnectorScope.PERSONAL.value
        connector.created_by = "user-1"
        tx = AsyncMock()
        tx.get_user_by_user_id = AsyncMock(side_effect=Exception("db error"))
        provider = MagicMock()

        @asynccontextmanager
        async def _tx():
            yield tx

        provider.transaction = _tx
        connector.data_store_provider = provider
        await connector._create_record_groups_for_buckets(["b1"])

    @pytest.mark.asyncio
    async def test_skip_none_bucket_names(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        await connector._create_record_groups_for_buckets([None, "b1", None])
        assert connector.data_entities_processor.on_new_record_groups.await_count == 1

    @pytest.mark.asyncio
    async def test_lock_timeout_retry(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        connector.data_entities_processor.on_new_record_groups = AsyncMock(
            side_effect=[Exception("timeout waiting to lock key"), None]
        )
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await connector._create_record_groups_for_buckets(["b1"])

    @pytest.mark.asyncio
    async def test_lock_timeout_exhausted(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        connector.data_entities_processor.on_new_record_groups = AsyncMock(
            side_effect=Exception("timeout waiting to lock key")
        )
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await connector._create_record_groups_for_buckets(["b1"])

    @pytest.mark.asyncio
    async def test_non_lock_error(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        connector.data_entities_processor.on_new_record_groups = AsyncMock(
            side_effect=Exception("other error")
        )
        await connector._create_record_groups_for_buckets(["b1"])


class TestGetDateFilters95:
    def test_with_modified_before(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.get_datetime_iso.return_value = (None, "2025-12-31T23:59:59+00:00")

        def side_effect(key):
            if key == SyncFilterKey.MODIFIED:
                return mock_filter
            return None

        connector.sync_filters = MagicMock()
        connector.sync_filters.get.side_effect = side_effect
        result = connector._get_date_filters()
        assert result[1] is not None

    def test_with_both_created_filters(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.get_datetime_iso.return_value = ("2025-01-01T00:00:00+00:00", "2025-12-31T23:59:59+00:00")

        def side_effect(key):
            if key == SyncFilterKey.CREATED:
                return mock_filter
            return None

        connector.sync_filters = MagicMock()
        connector.sync_filters.get.side_effect = side_effect
        result = connector._get_date_filters()
        assert result[2] is not None
        assert result[3] is not None


class TestPassDateFilters95:
    def test_no_last_modified(self, connector):
        obj = {"Key": "file.txt"}
        assert connector._pass_date_filters(obj, 100, None, None, None) is True

    def test_non_string_last_modified(self, connector):
        obj = {"Key": "file.txt", "LastModified": 12345}
        assert connector._pass_date_filters(obj, 100, None, None, None) is True

    def test_invalid_iso_string(self, connector):
        obj = {"Key": "file.txt", "LastModified": "not-a-date"}
        assert connector._pass_date_filters(obj, 100, None, None, None) is True

    def test_modified_before_cutoff(self, connector):
        past_ms = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        obj = {"Key": "file.txt", "LastModified": "2025-06-01T00:00:00Z"}
        assert connector._pass_date_filters(obj, None, past_ms, None, None) is False

    def test_created_after_cutoff(self, connector):
        future_ms = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        obj = {"Key": "file.txt", "LastModified": "2025-06-01T00:00:00Z", "TimeCreated": "2025-01-01T00:00:00Z"}
        assert connector._pass_date_filters(obj, None, None, future_ms, None) is False

    def test_created_before_cutoff(self, connector):
        past_ms = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        obj = {"Key": "file.txt", "LastModified": "2025-06-01T00:00:00Z", "TimeCreated": "2025-06-01T00:00:00Z"}
        assert connector._pass_date_filters(obj, None, None, None, past_ms) is False

    def test_time_created_invalid_iso(self, connector):
        obj = {"Key": "file.txt", "LastModified": "2025-06-01T00:00:00Z", "TimeCreated": "invalid"}
        assert connector._pass_date_filters(obj, None, None, 100, None) is True

    def test_time_created_not_string(self, connector):
        obj = {"Key": "file.txt", "LastModified": "2025-06-01T00:00:00Z", "TimeCreated": 12345}
        assert connector._pass_date_filters(obj, None, None, 100, None) is True


class TestProcessRecordsWithRetry95:
    @pytest.mark.asyncio
    async def test_lock_timeout_then_success(self, connector):
        connector.data_entities_processor.on_new_records = AsyncMock(
            side_effect=[Exception("timeout waiting to lock key"), None]
        )
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await connector._process_records_with_retry([(MagicMock(), [])])

    @pytest.mark.asyncio
    async def test_lock_timeout_exhausted(self, connector):
        connector.data_entities_processor.on_new_records = AsyncMock(
            side_effect=Exception("timeout waiting to lock key")
        )
        with patch("asyncio.sleep", new_callable=AsyncMock):
            with pytest.raises(Exception, match="timeout"):
                await connector._process_records_with_retry([(MagicMock(), [])])


class TestSyncBucket95:
    @pytest.mark.asyncio
    async def test_sync_bucket_not_initialized(self, connector):
        connector.data_source = None
        with pytest.raises(ConnectionError):
            await connector._sync_bucket("bucket")

    @pytest.mark.asyncio
    async def test_sync_bucket_access_denied(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(
            return_value=_make_response(False, error="403 PermissionDenied")
        )
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        await connector._sync_bucket("bucket")

    @pytest.mark.asyncio
    async def test_sync_bucket_generic_error(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(
            return_value=_make_response(False, error="Something else")
        )
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        await connector._sync_bucket("bucket")

    @pytest.mark.asyncio
    async def test_sync_bucket_no_contents(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(
            return_value=_make_response(True, {})
        )
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        await connector._sync_bucket("bucket")

    @pytest.mark.asyncio
    async def test_sync_bucket_with_objects(self, connector):
        objects_data = {
            "Contents": [
                {"Key": "file.txt", "LastModified": "2025-06-01T00:00:00Z", "Size": 100},
                {"Key": "folder/", "LastModified": "2025-06-01T00:00:00Z"},
                {"Key": "dir/nested.pdf", "LastModified": "2025-06-01T00:00:00Z", "Size": 200},
            ],
            "IsTruncated": False,
        }
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(
            return_value=_make_response(True, objects_data)
        )
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        connector._process_gcs_object = AsyncMock(return_value=(MagicMock(), []))
        connector._ensure_parent_folders_exist = AsyncMock()
        connector._process_records_with_retry = AsyncMock()
        await connector._sync_bucket("bucket")
        connector._process_records_with_retry.assert_awaited()

    @pytest.mark.asyncio
    async def test_sync_bucket_logs_one_summary(self, connector, caplog) -> None:
        connector.logger = logging.getLogger("test.gcs.bucket_summary")
        caplog.set_level(logging.DEBUG, logger="test.gcs.bucket_summary")
        objects_data = {
            "Contents": [
                {"Key": "a.txt", "LastModified": "2025-06-01T00:00:00Z", "Size": 100},
                {"Key": "b.txt", "LastModified": "2025-06-01T00:00:00Z", "Size": 200},
            ],
            "IsTruncated": False,
        }
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(return_value=_make_response(True, objects_data))
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        connector._process_gcs_object = AsyncMock(return_value=(MagicMock(), []))
        connector._ensure_parent_folders_exist = AsyncMock()
        connector._process_records_with_retry = AsyncMock()

        await connector._sync_bucket("bucket")

        logged_line(caplog.records, logging.DEBUG, "Processing 2 objects from bucket bucket")
        fields = log_record_fields(logged_line(caplog.records, logging.INFO, "Listed the bucket"))
        assert (fields["bucket"], fields["records_listed"], fields["complete"]) == ("bucket", 2, True)

    @pytest.mark.asyncio
    async def test_sync_bucket_with_extension_filter(self, connector):
        ext_filter = MagicMock()
        ext_filter.is_empty.return_value = False
        ext_filter.value = ["pdf"]
        ext_filter.operator_value = "in"
        sync_filters = MagicMock()
        sync_filters.get.side_effect = lambda key: ext_filter if key == "file_extensions" else None
        connector.sync_filters = sync_filters

        objects_data = {
            "Contents": [
                {"Key": "file.txt", "LastModified": "2025-06-01T00:00:00Z"},
                {"Key": "report.pdf", "LastModified": "2025-06-01T00:00:00Z", "Size": 100},
            ],
            "IsTruncated": False,
        }
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(
            return_value=_make_response(True, objects_data)
        )
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        connector._process_gcs_object = AsyncMock(return_value=(MagicMock(), []))
        connector._ensure_parent_folders_exist = AsyncMock()
        connector._process_records_with_retry = AsyncMock()
        await connector._sync_bucket("bucket")

    @pytest.mark.asyncio
    async def test_sync_bucket_with_pagination(self, connector):
        page1 = {
            "Contents": [{"Key": "file1.txt", "LastModified": "2025-06-01T00:00:00Z", "Size": 10}],
            "IsTruncated": True,
            "NextContinuationToken": "token123",
        }
        page2 = {
            "Contents": [{"Key": "file2.txt", "LastModified": "2025-06-01T00:00:00Z", "Size": 20}],
            "IsTruncated": False,
        }
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(side_effect=[
            _make_response(True, page1),
            _make_response(True, page2),
        ])
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        connector._process_gcs_object = AsyncMock(return_value=(MagicMock(), []))
        connector._ensure_parent_folders_exist = AsyncMock()
        connector._process_records_with_retry = AsyncMock()
        await connector._sync_bucket("bucket")

    @pytest.mark.asyncio
    async def test_sync_bucket_incremental_with_sync_point(self, connector):
        objects_data = {
            "Contents": [{"Key": "file.txt", "LastModified": "2025-06-01T00:00:00Z", "Size": 10}],
            "IsTruncated": False,
        }
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(
            return_value=_make_response(True, objects_data)
        )
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(
            return_value={"page_token": "old_token", "last_sync_time": 1000000}
        )
        connector.record_sync_point.update_sync_point = AsyncMock()
        connector._process_gcs_object = AsyncMock(return_value=(MagicMock(), []))
        connector._ensure_parent_folders_exist = AsyncMock()
        connector._process_records_with_retry = AsyncMock()
        await connector._sync_bucket("bucket")

    @pytest.mark.asyncio
    async def test_sync_bucket_object_processing_error(self, connector):
        objects_data = {
            "Contents": [{"Key": "bad.txt", "LastModified": "2025-06-01T00:00:00Z"}],
            "IsTruncated": False,
        }
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(
            return_value=_make_response(True, objects_data)
        )
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        connector._process_gcs_object = AsyncMock(side_effect=Exception("obj error"))
        connector._ensure_parent_folders_exist = AsyncMock()
        await connector._sync_bucket("bucket")

    @pytest.mark.asyncio
    async def test_sync_bucket_exception_in_loop(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(side_effect=Exception("connection error"))
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        await connector._sync_bucket("bucket")

    @pytest.mark.asyncio
    async def test_sync_bucket_file_no_extension_with_filter(self, connector):
        ext_filter = MagicMock()
        ext_filter.is_empty.return_value = False
        ext_filter.value = ["pdf"]
        ext_filter.operator_value = "in"
        sync_filters = MagicMock()
        sync_filters.get.side_effect = lambda key: ext_filter if key == "file_extensions" else None
        connector.sync_filters = sync_filters

        objects_data = {
            "Contents": [{"Key": "Makefile", "LastModified": "2025-06-01T00:00:00Z"}],
            "IsTruncated": False,
        }
        connector.data_source = MagicMock()
        connector.data_source.list_blobs = AsyncMock(
            return_value=_make_response(True, objects_data)
        )
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        await connector._sync_bucket("bucket")



class TestEnsureParentFoldersExist95:
    @pytest.mark.asyncio
    async def test_empty_segments(self, connector):
        await connector._ensure_parent_folders_exist("bucket", [])
        connector.data_entities_processor.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_single_segment(self, connector):
        connector._create_gcs_permissions = AsyncMock(return_value=[])
        connector._process_records_with_retry = AsyncMock()
        await connector._ensure_parent_folders_exist("bucket", ["folder"])
        connector._process_records_with_retry.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_multiple_segments(self, connector):
        connector._create_gcs_permissions = AsyncMock(return_value=[])
        connector._process_records_with_retry = AsyncMock()
        await connector._ensure_parent_folders_exist("bucket", ["a", "a/b", "a/b/c"])
        assert connector._process_records_with_retry.await_count == 3


class TestProcessGcsObject95:
    @pytest.mark.asyncio
    async def test_empty_key(self, connector):
        record, perms = await connector._process_gcs_object({"Key": ""}, "bucket")
        assert record is None

    @pytest.mark.asyncio
    async def test_slash_only_key(self, connector):
        record, perms = await connector._process_gcs_object({"Key": "/"}, "bucket")
        assert record is None

    @pytest.mark.asyncio
    async def test_new_file(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        obj = {
            "Key": "path/file.txt",
            "LastModified": "2025-06-01T00:00:00Z",
            "TimeCreated": "2025-05-01T00:00:00Z",
            "Size": 1024,
            "ContentType": "text/plain",
            "Md5Hash": "abc123",
            "Crc32c": "xyz",
        }
        record, perms = await connector._process_gcs_object(obj, "bucket")
        assert record is not None
        assert record.record_name == "file.txt"
        assert record.is_file is True
        assert record.extension == "txt"

    @pytest.mark.asyncio
    async def test_folder_object(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        obj = {
            "Key": "folder/",
            "LastModified": "2025-06-01T00:00:00Z",
        }
        record, perms = await connector._process_gcs_object(obj, "bucket")
        assert record is not None
        assert record.is_file is False

    @pytest.mark.asyncio
    async def test_a_folder_marker_is_text_directory_whatever_its_content_type(self, connector) -> None:
        connector.scope = ConnectorScope.TEAM.value
        obj = {"Key": "folder/", "LastModified": "2025-06-01T00:00:00Z",
               "ContentType": "application/x-www-form-urlencoded;charset=UTF-8"}
        record, _ = await connector._process_gcs_object(obj, "bucket")
        assert record.mime_type == MimeTypes.FOLDER.value

    @pytest.mark.asyncio
    async def test_existing_record_content_changed(self, connector):
        existing = MagicMock()
        existing.id = "existing-id"
        existing.external_revision_id = "old_md5"
        existing.external_record_id = "bucket/file.txt"
        existing.version = 1
        existing.source_created_at = 1700000000000
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        connector.scope = ConnectorScope.TEAM.value

        obj = {
            "Key": "file.txt",
            "LastModified": "2025-06-01T00:00:00Z",
            "Md5Hash": "new_md5",
            "Size": 100,
        }
        record, perms = await connector._process_gcs_object(obj, "bucket")
        assert record is not None
        assert record.version == 2

    @pytest.mark.asyncio
    async def test_existing_record_same_revision(self, connector):
        existing = MagicMock()
        existing.id = "existing-id"
        existing.external_revision_id = "same_md5"
        existing.external_record_id = "bucket/file.txt"
        existing.version = 1
        existing.source_created_at = 1700000000000
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        connector.scope = ConnectorScope.TEAM.value

        obj = {
            "Key": "file.txt",
            "LastModified": "2025-06-01T00:00:00Z",
            "Md5Hash": "same_md5",
            "Size": 100,
        }
        record, perms = await connector._process_gcs_object(obj, "bucket")
        assert record is not None

    @pytest.mark.asyncio
    async def test_move_detected(self, connector):
        existing = MagicMock()
        existing.id = "moved-id"
        existing.external_record_id = "bucket/old/file.txt"
        existing.external_record_group_id = "bucket"
        existing.external_revision_id = "same_md5"
        existing.version = 0
        existing.source_created_at = 1700000000000
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        connector.data_entities_processor.get_record_by_external_revision_id = AsyncMock(return_value=existing)
        # The old key is gone from the bucket, so equal content at the new key is a move.
        connector.data_source = MagicMock(list_blobs=AsyncMock(return_value=MagicMock(success=True, data={"Contents": []})))
        connector.scope = ConnectorScope.TEAM.value

        obj = {
            "Key": "new/file.txt",
            "LastModified": "2025-06-01T00:00:00Z",
            "Md5Hash": "same_md5",
            "Size": 100,
        }
        record, perms = await connector._process_gcs_object(obj, "bucket")
        assert record is not None
        assert record.id == "moved-id"

    @pytest.mark.asyncio
    async def test_no_revision_available(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        obj = {
            "Key": "file.txt",
            "LastModified": "2025-06-01T00:00:00Z",
            "Size": 100,
        }
        record, perms = await connector._process_gcs_object(obj, "bucket")
        assert record is not None

    @pytest.mark.asyncio
    async def test_missing_revision_ids(self, connector):
        existing = MagicMock()
        existing.id = "ex-id"
        existing.external_revision_id = ""
        existing.external_record_id = "bucket/file.txt"
        existing.version = 0
        existing.source_created_at = 1700000000000
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        connector.scope = ConnectorScope.TEAM.value

        obj = {"Key": "file.txt", "LastModified": "2025-06-01T00:00:00Z", "Size": 100}
        record, perms = await connector._process_gcs_object(obj, "bucket")
        assert record is not None

    @pytest.mark.asyncio
    async def test_indexing_filter_disables_indexing(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        mock_indexing_filters = MagicMock()
        mock_indexing_filters.is_enabled.return_value = False
        connector.indexing_filters = mock_indexing_filters

        obj = {
            "Key": "file.txt",
            "LastModified": "2025-06-01T00:00:00Z",
            "Md5Hash": "abc",
            "Size": 100,
        }
        record, perms = await connector._process_gcs_object(obj, "bucket")
        assert record is not None
        assert record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_invalid_last_modified(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        obj = {"Key": "file.txt", "LastModified": "invalid-date", "Size": 100}
        record, perms = await connector._process_gcs_object(obj, "bucket")
        assert record is not None

    @pytest.mark.asyncio
    async def test_no_last_modified(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        obj = {"Key": "file.txt", "Size": 100}
        record, perms = await connector._process_gcs_object(obj, "bucket")
        assert record is not None

    @pytest.mark.asyncio
    async def test_exception_in_processing(self, connector):
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=Exception("db err"))
        obj = {"Key": "file.txt", "LastModified": "2025-06-01T00:00:00Z", "Size": 100}
        record, perms = await connector._process_gcs_object(obj, "bucket")
        assert record is None


class TestCreateGcsPermissions95:
    @pytest.mark.asyncio
    async def test_team_scope(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        perms = await connector._create_gcs_permissions("bucket", "key")
        assert perms == []

    @pytest.mark.asyncio
    async def test_personal_scope_with_creator(self, connector):
        connector.scope = ConnectorScope.PERSONAL.value
        connector.created_by = "user-1"
        perms = await connector._create_gcs_permissions("bucket", "key")
        assert perms == []

    @pytest.mark.asyncio
    async def test_personal_scope_no_creator(self, connector):
        connector.scope = ConnectorScope.PERSONAL.value
        connector.created_by = None
        perms = await connector._create_gcs_permissions("bucket", "key")
        assert perms == []

    @pytest.mark.asyncio
    async def test_personal_scope_user_lookup_fails(self, connector):
        connector.scope = ConnectorScope.PERSONAL.value
        connector.created_by = "user-1"
        tx = AsyncMock()
        tx.get_user_by_user_id = AsyncMock(side_effect=Exception("db error"))
        provider = MagicMock()

        @asynccontextmanager
        async def _tx():
            yield tx

        provider.transaction = _tx
        connector.data_store_provider = provider
        perms = await connector._create_gcs_permissions("bucket", "key")
        assert perms == []

    @pytest.mark.asyncio
    async def test_personal_scope_user_no_email(self, connector):
        connector.scope = ConnectorScope.PERSONAL.value
        connector.created_by = "user-1"
        connector.data_store_provider = _make_mock_data_store_provider(user={"email": None})
        perms = await connector._create_gcs_permissions("bucket", "key")
        assert perms == []


class TestTestConnectionAndAccess95:
    @pytest.mark.asyncio
    async def test_not_initialized(self, connector):
        connector.data_source = None
        assert await connector.test_connection_and_access() is False

    @pytest.mark.asyncio
    async def test_success(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=_make_response(True))
        assert await connector.test_connection_and_access() is True

    @pytest.mark.asyncio
    async def test_failure(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=_make_response(False, error="err"))
        assert await connector.test_connection_and_access() is False

    @pytest.mark.asyncio
    async def test_exception(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(side_effect=Exception("network"))
        assert await connector.test_connection_and_access() is False


class TestGetSignedUrl95:
    @pytest.mark.asyncio
    async def test_not_initialized(self, connector):
        connector.data_source = None
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(MagicMock())
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_no_bucket(self, connector):
        connector.data_source = MagicMock()
        record = MagicMock(id="r1", external_record_group_id=None)
        assert await connector.get_signed_url(record) is None

    @pytest.mark.asyncio
    async def test_no_external_record_id(self, connector):
        connector.data_source = MagicMock()
        record = MagicMock(id="r1", external_record_group_id="bucket", external_record_id=None)
        assert await connector.get_signed_url(record) is None

    @pytest.mark.asyncio
    async def test_success(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_signed_url = AsyncMock(
            return_value=_make_response(True, {"url": "https://signed.url"})
        )
        record = MagicMock(id="r1", external_record_group_id="bucket",
                           external_record_id="bucket/file.txt", record_name="file.txt")
        result = await connector.get_signed_url(record)
        assert result == "https://signed.url"
        # A file link works for at most one hour.
        assert connector.data_source.generate_signed_url.await_args.kwargs["expiration"] == 3600

    @pytest.mark.asyncio
    async def test_access_denied(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_signed_url = AsyncMock(
            return_value=_make_response(False, error="403 Forbidden", status_code=403)
        )
        record = MagicMock(id="r1", external_record_group_id="bucket",
                           external_record_id="bucket/file.txt", record_name="file.txt")
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(record)
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_not_found(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_signed_url = AsyncMock(
            return_value=_make_response(False, error="404 NotFound", status_code=404)
        )
        record = MagicMock(id="r1", external_record_group_id="bucket",
                           external_record_id="bucket/file.txt", record_name="file.txt")
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(record)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_object_key_does_not_pick_the_status(self, connector):
        """The GCS error text embeds bucket and key, so matching phrases in it
        let a key like "hr/permissions/2024.xlsx" report a deleted object as 403."""
        connector.data_source = MagicMock()
        connector.data_source.generate_signed_url = AsyncMock(
            return_value=_make_response(
                False,
                error="Blob not found: bucket/hr/permissions/2024.xlsx",
                status_code=404,
            )
        )
        record = MagicMock(id="r1", external_record_group_id="bucket",
                           external_record_id="bucket/hr/permissions/2024.xlsx",
                           record_name="2024.xlsx")
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(record)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_denial_on_a_key_containing_404_is_still_403(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_signed_url = AsyncMock(
            return_value=_make_response(
                False,
                error="GCS API error: reports/404-page-analysis.pdf",
                status_code=403,
            )
        )
        record = MagicMock(id="r1", external_record_group_id="bucket",
                           external_record_id="bucket/reports/404-page-analysis.pdf",
                           record_name="404-page-analysis.pdf")
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(record)
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_other_failure(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_signed_url = AsyncMock(
            return_value=_make_response(False, error="timeout")
        )
        record = MagicMock(id="r1", external_record_group_id="bucket",
                           external_record_id="bucket/file.txt", record_name="file.txt")
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(record)
        assert exc_info.value.status_code == 500

    @pytest.mark.asyncio
    async def test_exception(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_signed_url = AsyncMock(side_effect=Exception("err"))
        record = MagicMock(id="r1", external_record_group_id="bucket",
                           external_record_id="bucket/file.txt", record_name="file.txt")
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(record)
        assert exc_info.value.status_code == 500

    @pytest.mark.asyncio
    async def test_key_without_bucket_prefix(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_signed_url = AsyncMock(
            return_value=_make_response(True, {"url": "https://signed.url"})
        )
        record = MagicMock(id="r1", external_record_group_id="bucket",
                           external_record_id="/path/file.txt", record_name="file.txt")
        result = await connector.get_signed_url(record)
        assert result is not None


class TestStreamRecord95:
    @pytest.mark.asyncio
    async def test_folder_raises(self, connector):
        from fastapi import HTTPException
        record = MagicMock(spec=FileRecord)
        record.is_file = False
        with pytest.raises(HTTPException):
            await connector.stream_record(record)

    @pytest.mark.asyncio
    async def test_no_signed_url_raises(self, connector):
        from fastapi import HTTPException
        record = MagicMock()
        record.is_file = True
        connector.get_signed_url = AsyncMock(return_value=None)
        with pytest.raises(HTTPException):
            await connector.stream_record(record)

    @pytest.mark.asyncio
    async def test_success(self, connector):
        record = MagicMock()
        record.is_file = True
        record.record_name = "file.txt"
        record.id = "r1"
        record.mime_type = "text/plain"
        connector.get_signed_url = AsyncMock(return_value="https://signed.url")
        with patch("app.connectors.sources.google_cloud_storage.connector.create_stream_record_response") as mock_create:
            mock_create.return_value = MagicMock()
            result = await connector.stream_record(record)
            mock_create.assert_called_once()


class TestGetFilterOptions95:
    @pytest.mark.asyncio
    async def test_buckets(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {"Buckets": [{"name": "b1"}, {"name": "b2"}]})
        )
        result = await connector.get_filter_options("buckets")
        assert result.success is True
        assert len(result.options) == 2

    @pytest.mark.asyncio
    async def test_unsupported_key(self, connector):
        with pytest.raises(ValueError, match="Unsupported"):
            await connector.get_filter_options("invalid")

    @pytest.mark.asyncio
    async def test_not_initialized(self, connector):
        connector.data_source = None
        result = await connector.get_filter_options("buckets")
        assert result.success is False

    @pytest.mark.asyncio
    async def test_list_fails(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=_make_response(False, error="err"))
        with pytest.raises(RuntimeError, match="Failed to list buckets: err"):
            await connector.get_filter_options("buckets")

    @pytest.mark.asyncio
    async def test_no_buckets_key(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=_make_response(True, {}))
        result = await connector.get_filter_options("buckets")
        assert result.success is True
        assert len(result.options) == 0

    @pytest.mark.asyncio
    async def test_search(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {"Buckets": [{"name": "prod-data"}, {"name": "dev-logs"}]})
        )
        result = await connector.get_filter_options("buckets", search="prod")
        assert len(result.options) == 1

    @pytest.mark.asyncio
    async def test_pagination(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {"Buckets": [{"name": f"b{i}"} for i in range(5)]})
        )
        result = await connector.get_filter_options("buckets", page=1, limit=2)
        assert len(result.options) == 2
        assert result.has_more is True

    @pytest.mark.asyncio
    async def test_exception(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(side_effect=Exception("err"))
        with pytest.raises(Exception, match="err"):
            await connector.get_filter_options("buckets")


class TestReindexRecords95:
    @pytest.mark.asyncio
    async def test_empty(self, connector):
        await connector.reindex_records([])

    @pytest.mark.asyncio
    async def test_not_initialized(self, connector):
        connector.data_source = None
        with pytest.raises(Exception, match="not initialized"):
            await connector.reindex_records([MagicMock()])

    @pytest.mark.asyncio
    async def test_updated_and_non_updated(self, connector):
        connector.data_source = MagicMock()
        connector._check_and_fetch_updated_record = AsyncMock(
            side_effect=[(MagicMock(), []), None]
        )
        connector.data_entities_processor.reindex_existing_records = AsyncMock()
        await connector.reindex_records([MagicMock(id="r1"), MagicMock(id="r2")])
        connector.data_entities_processor.on_new_records.assert_awaited_once()
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_check_record_exception_continues(self, connector):
        connector.data_source = MagicMock()
        connector._check_and_fetch_updated_record = AsyncMock(side_effect=Exception("err"))
        connector.data_entities_processor.reindex_existing_records = AsyncMock()
        await connector.reindex_records([MagicMock(id="r1")])

    @pytest.mark.asyncio
    async def test_reindex_raises(self, connector):
        connector.data_source = MagicMock()
        connector._check_and_fetch_updated_record = AsyncMock(return_value=(MagicMock(), []))
        connector.data_entities_processor.on_new_records = AsyncMock(side_effect=RuntimeError("fatal"))
        with pytest.raises(RuntimeError):
            await connector.reindex_records([MagicMock(id="r1")])


class TestCheckAndFetchUpdatedRecord95:
    @pytest.mark.asyncio
    async def test_missing_bucket(self, connector):
        connector.data_source = MagicMock()
        record = MagicMock(id="r1", external_record_group_id=None, external_record_id="k")
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_missing_external_record_id(self, connector):
        connector.data_source = MagicMock()
        record = MagicMock(id="r1", external_record_group_id="bucket", external_record_id=None)
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_key(self, connector):
        connector.data_source = MagicMock()
        record = MagicMock(id="r1", external_record_group_id="bucket", external_record_id="bucket/")
        connector.data_source.head_blob = AsyncMock(return_value=_make_response(True, {}))
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_head_blob_fails(self, connector):
        connector.data_source = MagicMock()
        record = MagicMock(
            id="r1", external_record_group_id="bucket",
            external_record_id="bucket/file.txt"
        )
        connector.data_source.head_blob = AsyncMock(return_value=_make_response(False))
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_no_metadata(self, connector):
        connector.data_source = MagicMock()
        record = MagicMock(
            id="r1", external_record_group_id="bucket",
            external_record_id="bucket/file.txt"
        )
        connector.data_source.head_blob = AsyncMock(return_value=_make_response(True, None))
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_same_revision(self, connector):
        connector.data_source = MagicMock()
        record = MagicMock(
            id="r1", external_record_group_id="bucket",
            external_record_id="bucket/file.txt",
            external_revision_id="same_md5", version=1, source_created_at=1700000000000,
        )
        connector.data_source.head_blob = AsyncMock(
            return_value=_make_response(True, {"Md5Hash": "same_md5", "LastModified": "2025-06-01T00:00:00Z"})
        )
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_revision_changed(self, connector):
        connector.data_source = MagicMock()
        connector.scope = ConnectorScope.TEAM.value
        record = MagicMock(
            id="r1", external_record_group_id="bucket",
            external_record_id="bucket/file.txt",
            external_revision_id="old_md5", version=1, source_created_at=1700000000000,
        )
        connector.data_source.head_blob = AsyncMock(
            return_value=_make_response(True, {
                "Md5Hash": "new_md5",
                "LastModified": "2025-06-01T00:00:00Z",
                "ContentType": "text/plain",
                "ContentLength": 2048,
            })
        )
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is not None
        updated_record, perms = result
        assert updated_record.version == 2

    @pytest.mark.asyncio
    async def test_missing_current_revision(self, connector):
        connector.data_source = MagicMock()
        connector.scope = ConnectorScope.TEAM.value
        record = MagicMock(
            id="r1", external_record_group_id="bucket",
            external_record_id="bucket/file.txt",
            external_revision_id="old", version=0, source_created_at=1700000000000,
        )
        connector.data_source.head_blob = AsyncMock(
            return_value=_make_response(True, {"LastModified": "2025-06-01T00:00:00Z", "ContentLength": 100})
        )
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is not None

    @pytest.mark.asyncio
    async def test_missing_stored_revision(self, connector):
        connector.data_source = MagicMock()
        connector.scope = ConnectorScope.TEAM.value
        record = MagicMock(
            id="r1", external_record_group_id="bucket",
            external_record_id="bucket/file.txt",
            external_revision_id=None, version=0, source_created_at=1700000000000,
        )
        connector.data_source.head_blob = AsyncMock(
            return_value=_make_response(True, {"Md5Hash": "abc", "LastModified": "2025-06-01T00:00:00Z", "ContentLength": 100})
        )
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is not None

    @pytest.mark.asyncio
    async def test_indexing_disabled(self, connector):
        connector.data_source = MagicMock()
        connector.scope = ConnectorScope.TEAM.value
        mock_indexing_filters = MagicMock()
        mock_indexing_filters.is_enabled.return_value = False
        connector.indexing_filters = mock_indexing_filters
        record = MagicMock(
            id="r1", external_record_group_id="bucket",
            external_record_id="bucket/file.txt",
            external_revision_id="old", version=0, source_created_at=1700000000000,
        )
        connector.data_source.head_blob = AsyncMock(
            return_value=_make_response(True, {"Md5Hash": "new", "LastModified": "2025-06-01T00:00:00Z", "ContentLength": 100})
        )
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is not None
        assert result[0].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value

    @pytest.mark.asyncio
    async def test_exception(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.head_blob = AsyncMock(side_effect=Exception("err"))
        record = MagicMock(
            id="r1", external_record_group_id="bucket",
            external_record_id="bucket/file.txt",
        )
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is None

    @pytest.mark.asyncio
    async def test_key_without_bucket_prefix(self, connector):
        connector.data_source = MagicMock()
        connector.scope = ConnectorScope.TEAM.value
        record = MagicMock(
            id="r1", external_record_group_id="bucket",
            external_record_id="/file.txt",
            external_revision_id="old", version=0, source_created_at=1700000000000,
        )
        connector.data_source.head_blob = AsyncMock(
            return_value=_make_response(True, {"Md5Hash": "new", "LastModified": "2025-06-01T00:00:00Z", "ContentLength": 100})
        )
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is not None

    @pytest.mark.asyncio
    async def test_folder_record(self, connector):
        connector.data_source = MagicMock()
        connector.scope = ConnectorScope.TEAM.value
        record = MagicMock(
            id="r1", external_record_group_id="bucket",
            external_record_id="bucket/folder/",
            external_revision_id="old", version=0, source_created_at=1700000000000,
        )
        connector.data_source.head_blob = AsyncMock(
            return_value=_make_response(True, {"Md5Hash": "new", "LastModified": "2025-06-01T00:00:00Z"})
        )
        result = await connector._check_and_fetch_updated_record("org-1", record)
        assert result is not None


class TestRunIncrementalSync95:
    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_not_initialized(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = None
        with pytest.raises(ConnectionError):
            await connector.run_incremental_sync()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_selected_buckets(self, mock_filters, connector):
        bucket_filter = MagicMock()
        bucket_filter.value = ["inc-bucket"]
        sync_filters = MagicMock()
        sync_filters.get.return_value = bucket_filter
        mock_filters.return_value = (sync_filters, FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = None
        connector._sync_bucket = AsyncMock()
        await connector.run_incremental_sync()
        connector._sync_bucket.assert_awaited_once_with("inc-bucket")

    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_list_buckets(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = None
        connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {"Buckets": [{"name": "auto-bucket"}]})
        )
        connector._sync_bucket = AsyncMock()
        await connector.run_incremental_sync()
        connector._sync_bucket.assert_awaited_once_with("auto-bucket")

    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_no_buckets_to_sync(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = None
        connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {})
        )
        await connector.run_incremental_sync()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_skip_none_buckets(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = None
        connector.data_source.list_buckets = AsyncMock(
            return_value=_make_response(True, {"Buckets": [{"name": None}]})
        )
        connector._sync_bucket = AsyncMock()
        await connector.run_incremental_sync()
        connector._sync_bucket.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_sync_error_continues(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = "bucket"
        connector._sync_bucket = AsyncMock(side_effect=Exception("sync err"))
        connector.notify = AsyncMock()
        with pytest.raises(RuntimeError, match=r"bucket \(Exception\)"):
            await connector.run_incremental_sync()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.google_cloud_storage.connector.load_connector_filters", new_callable=AsyncMock)
    async def test_fatal_error(self, mock_filters, connector):
        mock_filters.side_effect = RuntimeError("fatal")
        connector.data_source = MagicMock()
        with pytest.raises(RuntimeError):
            await connector.run_incremental_sync()


class TestCreateConnector95:
    @pytest.mark.asyncio
    async def test_create_connector(self, mock_logger_fullcov, mock_data_store_provider_fullcov, mock_config_service_fullcov):
        with patch("app.connectors.sources.google_cloud_storage.connector.GCSApp"):
            with patch("app.connectors.sources.google_cloud_storage.connector.GCSDataSourceEntitiesProcessor") as mock_proc_cls:
                mock_proc_instance = MagicMock()
                mock_proc_instance.initialize = AsyncMock()
                mock_proc_cls.return_value = mock_proc_instance
                result = await GCSConnector.create_connector(
                    logger=mock_logger_fullcov,
                    data_store_provider=mock_data_store_provider_fullcov,
                    config_service=mock_config_service_fullcov,
                    connector_id="gcs-new-1",
                    scope="personal",
                    created_by="test-user-id",
                    data_entities_processor=mock_proc_instance,
                )
                assert isinstance(result, GCSConnector)


class TestGetGcsRevisionId95:
    def test_generation_with_metageneration(self, connector):
        obj = {"Generation": "123", "Metageneration": "456"}
        assert connector._get_gcs_revision_id(obj) == "123:456"

    def test_generation_without_metageneration(self, connector):
        obj = {"Generation": "123"}
        assert connector._get_gcs_revision_id(obj) == "123"

    def test_empty_object(self, connector):
        assert connector._get_gcs_revision_id({}) == ""


def _stored_record(record_id: str, external_id: str, revision: str | None, *, mime_type: str = MimeTypes.FOLDER.value,
                   is_deleted: bool = False, connector: Connectors = Connectors.GCS) -> Record:
    """A record as ``get_record_by_external_id`` returns it: a base Record, which has no ``is_file``."""
    return Record(
        id=record_id, external_record_id=external_id, external_revision_id=revision, version=0,
        record_name=external_id.rsplit("/", 1)[-1] or "/", record_type=RecordType.FILE,
        origin=OriginTypes.CONNECTOR, connector_name=connector, connector_id="conn", mime_type=mime_type,
        is_deleted=is_deleted,
    )


class TestGCSEmptyPathSegments:
    """A key with an empty segment ("double//slash.txt") keeps it as a folder named "/"."""

    @pytest.mark.parametrize("key", ["double//slash.txt", "a///b//c.txt", "a//b/", "a/b/c.txt"])
    def test_a_full_listing_keeps_every_folder_the_key_implies(self, key: str) -> None:
        implied = {f"bucket/{s}" for s in get_folder_path_segments_from_key(key)}
        parent = get_parent_path_from_key(key)
        assert implied | ({f"bucket/{parent}"} if parent else set()) <= listed_record_ids("bucket", key)

    @pytest.mark.asyncio
    async def test_the_empty_segment_folder_is_saved_with_a_name(self, connector) -> None:
        connector.data_entities_processor.on_new_records = AsyncMock()
        connector._create_gcs_permissions = AsyncMock(return_value=[])

        await connector._ensure_parent_folders_exist(
            "bucket", get_folder_path_segments_from_key("double//slash.txt"))

        saved = [c.args[0][0][0] for c in connector.data_entities_processor.on_new_records.await_args_list]
        assert [(r.external_record_id, r.record_name, r.parent_external_record_id) for r in saved] == [
            ("bucket/double", "double", None),
            ("bucket/double/", "/", "bucket/double"),
        ]

    @pytest.mark.asyncio
    async def test_the_file_keeps_its_exact_key_under_that_folder(self, connector) -> None:
        connector.scope = ConnectorScope.TEAM.value
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        connector.data_entities_processor.get_record_by_external_revision_id = AsyncMock(return_value=None)

        record, _ = await connector._process_gcs_object(
            {"Key": "double//slash.txt", "Size": 1, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"},
            "bucket",
        )

        assert record.external_record_id == "bucket/double//slash.txt"
        assert record.parent_external_record_id == "bucket/double/"
        assert record.record_name == "slash.txt"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("key", "expected"), [
        ("double/", ("bucket/double", "double", None, "double")),
        ("double//", ("bucket/double/", "/", "bucket/double", "double/")),
        ("a//b/", ("bucket/a//b", "b", "bucket/a/", "a//b")),
    ])
    async def test_a_folder_marker_is_the_folder_its_key_stands_for(self, connector, key, expected) -> None:
        connector.scope = ConnectorScope.TEAM.value
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        connector.data_entities_processor.get_record_by_external_revision_id = AsyncMock(return_value=None)

        record, _ = await connector._process_gcs_object(
            {"Key": key, "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        assert (record.external_record_id, record.record_name, record.parent_external_record_id,
                record.path) == expected
        assert record.is_file is False

    @pytest.mark.asyncio
    async def test_the_empty_segment_folder_is_not_rebuilt_from_its_id_for_reindex(self, connector) -> None:
        # Read as a key, "bucket/double/" is the marker of "double", which is another folder.
        connector.data_entities_processor.reindex_existing_records = AsyncMock()
        connector.data_entities_processor.on_new_records = AsyncMock()
        connector.data_source = MagicMock()
        connector._check_and_fetch_updated_record = AsyncMock(return_value=None)
        folder = MagicMock(external_record_id="bucket/double/", mime_type=MimeTypes.FOLDER.value)
        # A file uploaded with a folder content type is still checked.
        file = MagicMock(external_record_id="bucket/notes", mime_type=MimeTypes.FOLDER.value)

        await connector.reindex_records([folder, file])

        assert [c.args[1] for c in connector._check_and_fetch_updated_record.await_args_list] == [file]
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once_with([file])

    @pytest.mark.asyncio
    async def test_a_marker_stored_under_its_raw_key_is_moved_to_its_folder_id_in_place(self, connector) -> None:
        # A new record would leave what points at the old one (a saved selection) pointing at nothing.
        connector.scope = ConnectorScope.TEAM.value
        legacy = MagicMock(id="legacy", external_record_id="bucket/d/", external_revision_id="m", version=0)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda _, eid: legacy if eid == "bucket/d/" else None)

        record, _ = await connector._process_gcs_object(
            {"Key": "d/", "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        assert (record.id, record.external_record_id) == ("legacy", "bucket/d")
        assert connector._moved_record_ids == {"legacy": "bucket/d/"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("canonical_revision", [None, "bucket/d/|"], ids=["made-for-a-child", "converted-marker"])
    async def test_a_record_already_at_a_markers_folder_id_is_kept(self, connector, canonical_revision) -> None:
        # The folder users browse holds the files; a legacy duplicate under the raw key is not looked up.
        connector.scope = ConnectorScope.TEAM.value
        legacy = MagicMock(id="legacy", external_record_id="bucket/d/", external_revision_id="m", version=0)
        canonical = MagicMock(id="canonical", external_record_id="bucket/d", external_revision_id=canonical_revision,
                              version=0)
        processor = connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda _, eid: {"bucket/d/": legacy, "bucket/d": canonical}.get(eid))

        record, _ = await connector._process_gcs_object(
            {"Key": "d/", "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        assert (record.id, record.external_record_id) == ("canonical", "bucket/d")
        assert connector._moved_record_ids == {}
        processor.get_record_by_external_id.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("own_legacy", [True, False], ids=["its-own-legacy-moves-in", "none-of-its-own"])
    async def test_a_nested_marker_at_another_markers_legacy_record(self, connector, own_legacy) -> None:
        # "bucket/d" is already the folder of "d/", whose legacy record still sits at "bucket/d/".
        connector.scope = ConnectorScope.TEAM.value
        occupant = _stored_record("legacy-d", "bucket/d/", "m", connector=Connectors.GCS)
        own = _stored_record("legacy-dd", "bucket/d//", "n", connector=Connectors.GCS)
        converted = _stored_record("d", "bucket/d", "bucket/d/|", connector=Connectors.GCS)
        stored = {"bucket/d/": occupant, "bucket/d": converted, **({"bucket/d//": own} if own_legacy else {})}
        processor = connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: stored.get(eid))
        processor.on_record_deleted = AsyncMock()

        record, _ = await connector._process_gcs_object(
            {"Key": "d//", "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        assert record.external_record_id == "bucket/d/"
        assert record.id == ("legacy-dd" if own_legacy else "legacy-d")
        processor.on_record_deleted.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("folder", ["placeholder", "listed-this-run", "listed-from-the-start"])
    async def test_a_nested_marker_waits_while_the_record_at_its_id_awaits_its_marker(self, connector, folder) -> None:
        # A listing resumed past "d/" (its page token saved before its move) before "d/" moved.
        connector.scope = ConnectorScope.TEAM.value
        occupant = _stored_record("legacy-d", "bucket/d/", "m", connector=Connectors.GCS)
        own = _stored_record("legacy-dd", "bucket/d//", "n", connector=Connectors.GCS)
        placeholder = _stored_record("d", "bucket/d", None, connector=Connectors.GCS)
        stored = {"bucket/d/": occupant, "bucket/d//": own, "bucket/d": placeholder}
        if folder == "listed-this-run":
            connector._listed_marker_ids.add("bucket/d")
        if folder != "listed-from-the-start":
            connector._resumed_buckets.add("bucket")
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda _, eid: stored.get(eid))

        record, _ = await connector._process_gcs_object(
            {"Key": "d//", "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        if folder == "placeholder":
            assert record is None and "legacy-d" not in connector._moved_record_ids
        else:
            assert record.id == "legacy-dd"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("resumed", [True, False], ids=["resumed", "from-the-start"])
    async def test_a_parent_whose_id_holds_an_unmoved_marker_waits_on_a_resumed_listing(self, connector, resumed) -> None:
        # "d///" needs the folder "bucket/d/", which still holds "d/"'s record under its raw key.
        connector.scope = ConnectorScope.TEAM.value
        stored = {
            "bucket/d/": _stored_record("legacy-d", "bucket/d/", "m", connector=Connectors.GCS),
            "bucket/d": _stored_record("d", "bucket/d", None, connector=Connectors.GCS),
        }
        processor = connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: stored.get(eid))
        processor.on_new_records = AsyncMock()
        if resumed:
            connector._resumed_buckets.add("bucket")

        if resumed:
            with pytest.raises(RuntimeError):
                await connector._ensure_parent_folders_exist("bucket", ["d", "d/"])
        else:
            await connector._ensure_parent_folders_exist("bucket", ["d", "d/"])
        saved = [c.args[0][0][0].external_record_id for c in processor.on_new_records.await_args_list]
        assert ("bucket/d/" in saved) is not resumed

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("case", "folder", "key", "outcome"), [
        # "/d//" lists before "d/": "bucket/d" written for it would stand where "d/"'s record moves.
        ("key-sorts-first", "d", "/d//", "waits-for-the-listing"),
        # "/d/" (the record's ID drops the slash) lists after "//d//".
        ("slashed-marker-follows", "d", "//d//", "waits-for-the-listing"),
        # "/!d/" lists after "!d/x.txt": "!" sorts before "/".
        ("name-sorting-before-a-slash", "!d", "!d/x.txt", "waits-for-the-listing"),
        ("resumed", "d", "d/x.txt", "fails"),
        ("marker-failed", "d", None, "fails"),
        ("folder-stored", "d", "/d//", "written"),
        # "d/" and any "/d/" list before "d/x.txt": passed and not saved, the marker is gone.
        ("in-order-key", "d", "d/x.txt", "written"),
        ("marker-listed", "d", "/d//", "written"),
        # The listing has listed every key: a marker it did not reach is gone.
        ("listing-complete", "d", None, "written"),
    ])
    async def test_a_parent_waits_for_its_markers_record_to_move_there(
            self, connector, case, folder, key, outcome) -> None:
        connector.scope = ConnectorScope.TEAM.value
        stored = {f"bucket/{folder}/": _stored_record("legacy-d", f"bucket/{folder}/", "m", connector=Connectors.GCS)}
        if case == "folder-stored":
            stored["bucket/d"] = _stored_record("d", "bucket/d", None, connector=Connectors.GCS)
        processor = connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: stored.get(eid))
        processor.on_new_records = AsyncMock()
        if case == "resumed":
            connector._resumed_buckets.add("bucket")
        if case == "marker-listed":
            connector._listed_marker_ids.add("bucket/d")
        if case == "marker-failed":
            connector._seen_marker_folders.add("bucket/d")

        if outcome == "written":
            await connector._ensure_parent_folders_exist("bucket", [folder], key)
            processor.on_new_records.assert_awaited_once()
            return
        with pytest.raises(AwaitsItsMarker if outcome == "waits-for-the-listing" else RuntimeError) as raised:
            await connector._ensure_parent_folders_exist("bucket", [folder], key)
        assert isinstance(raised.value, AwaitsItsMarker) is (outcome == "waits-for-the-listing")
        processor.on_new_records.assert_not_awaited()

    @pytest.mark.parametrize(("prefix", "folder", "key", "follows"), [
        ("", "d", "/d//", True),
        ("", "d", "//d//", True),
        ("", "d", "d/x", False),
        ("", "d", "/d/x", True),  # "d/" lists after it
        ("", "!d", "!d/x", True),
        ("", "!d", "/!d/x", True),
        ("a/", "a/b", "a/a.txt", True),
        ("a/", "a/b", "a/c.txt", False),
        ("a/b/", "a", "a/b/x", False),
        ("/", "d", "/a", True),
    ])
    def test_marker_may_follow(self, prefix, folder, key, follows) -> None:
        assert marker_may_follow(prefix, folder, key) is follows

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mime_type", ["application/pdf", MimeTypes.FOLDER.value])
    async def test_a_file_record_at_a_markers_folder_id_stays_the_files(self, connector, mime_type) -> None:
        connector.scope = ConnectorScope.TEAM.value
        # A file can carry the folder MIME type as its content type; its revision is still its content's.
        stored_file = _stored_record("file", "bucket/report.pdf", "m", mime_type=mime_type, connector=Connectors.GCS)
        legacy = _stored_record("legacy", "bucket/report.pdf/", "bucket/x", connector=Connectors.GCS)
        stored = {"bucket/report.pdf": stored_file, "bucket/report.pdf/": legacy}
        processor = connector.data_entities_processor
        processor.get_record_by_external_id = AsyncMock(side_effect=lambda _, eid: stored.get(eid))
        processor.on_record_deleted = AsyncMock()

        record, _ = await connector._process_gcs_object(
            {"Key": "report.pdf/", "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        assert (record.id, record.external_record_id) == ("legacy", "bucket/report.pdf/")
        assert (record.record_name, record.path) == ("report.pdf", "report.pdf")
        processor.on_record_deleted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_folder_whose_id_holds_a_failed_markers_record_waits(self, connector) -> None:
        # "d/" failed before its move was queued: "d//" must not take its record at "bucket/d/".
        connector.scope = ConnectorScope.TEAM.value
        connector._failed_legacy_ids = {"bucket/d/"}
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            return_value=MagicMock(id="legacy", external_record_id="bucket/d/", external_revision_id="m"))
        connector.data_entities_processor.on_new_records = AsyncMock()

        result = await connector._process_gcs_object(
            {"Key": "d//", "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        assert result == (None, [])
        with pytest.raises(RuntimeError):
            await connector._ensure_parent_folders_exist("bucket", ["d", "d/"])
        saved = [c.args[0][0][0].external_record_id for c in connector.data_entities_processor.on_new_records.await_args_list]
        assert "bucket/d/" not in saved

    @pytest.mark.asyncio
    async def test_a_marker_moving_off_an_id_does_not_lend_it_to_the_next_marker(self, connector) -> None:
        # "d/" moves the legacy record off "bucket/d/"; "d//" is the folder that ID now names.
        connector.scope = ConnectorScope.TEAM.value
        legacy = MagicMock(id="legacy", external_record_id="bucket/d/", external_revision_id="m", version=0)
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(
            side_effect=lambda _, eid: legacy if eid == "bucket/d/" else None)

        moved, _ = await connector._process_gcs_object(
            {"Key": "d/", "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")
        nested, _ = await connector._process_gcs_object(
            {"Key": "d//", "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        assert (moved.id, moved.external_record_id) == ("legacy", "bucket/d")
        assert nested.external_record_id == "bucket/d/" and nested.id != "legacy"

    @pytest.mark.asyncio
    async def test_a_folder_marker_is_never_taken_for_a_moved_record(self, connector) -> None:
        # Every empty marker has the same MD5, so a content match says nothing about a folder.
        connector.scope = ConnectorScope.TEAM.value
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        connector.data_entities_processor.get_record_by_external_revision_id = AsyncMock(
            return_value=MagicMock(id="other"))

        record, _ = await connector._process_gcs_object(
            {"Key": "b/", "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        connector.data_entities_processor.get_record_by_external_revision_id.assert_not_awaited()
        assert record.id != "other"

    @pytest.mark.parametrize("folder", [
        {"external_record_id": "bucket/a", "is_file": False},
        # Arango and PostgreSQL return a base Record, with no is_file; a marker stored before
        # this change is under its raw key.
        {"external_record_id": "bucket/a/", "spec": ["id", "external_record_id"]},
    ], ids=["typed-record", "legacy-marker-base-record"])
    async def test_a_file_never_takes_over_a_folder_record_with_the_same_content(self, connector, folder) -> None:
        # A marker stored before its revision was its key has the MD5 every empty file has.
        connector.scope = ConnectorScope.TEAM.value
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        connector.data_entities_processor.get_record_by_external_revision_id = AsyncMock(
            return_value=MagicMock(id="folder", **folder))
        connector.data_entities_processor.get_nodes_by_filters = AsyncMock(return_value=[])
        connector._still_in_bucket = AsyncMock(return_value=False)

        record, _ = await connector._process_gcs_object(
            {"Key": "c.txt", "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        assert record.id != "folder"
        assert "folder" not in connector._moved_record_ids

    async def test_a_renamed_file_with_the_folder_content_type_keeps_its_record(self, connector) -> None:
        # GCS keeps a file's own Content-Type, so a file can carry the folder MIME type.
        connector.scope = ConnectorScope.TEAM.value
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        connector.data_entities_processor.get_record_by_external_revision_id = AsyncMock(return_value=MagicMock(
            id="old", external_record_id="bucket/old.txt", is_file=True, mime_type=MimeTypes.FOLDER.value))
        connector._still_in_bucket = AsyncMock(return_value=False)

        record, _ = await connector._process_gcs_object(
            {"Key": "new.txt", "Size": 3, "Md5Hash": "m", "ContentType": MimeTypes.FOLDER.value,
             "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        assert record.id == "old"

    async def test_a_folder_marker_has_a_revision_no_file_content_can_match(self, connector) -> None:
        # Every empty object has the same MD5: an empty file's move lookup would find the marker.
        connector.scope = ConnectorScope.TEAM.value
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        record, _ = await connector._process_gcs_object(
            {"Key": "a/b/", "Size": 0, "Md5Hash": "m", "LastModified": "2025-06-01T00:00:00Z"}, "bucket")

        assert record.external_revision_id == "bucket/a/b/|"

    async def test_a_folder_record_is_not_refreshed_from_an_object_of_its_name(self, connector) -> None:
        # Read as a key, the marker "a/" stored as "bucket/a" names the file "a", which sync may exclude.
        connector.data_entities_processor.reindex_existing_records = AsyncMock()
        connector.data_entities_processor.on_new_records = AsyncMock()
        connector.data_source = MagicMock()
        connector._check_and_fetch_updated_record = AsyncMock(return_value=None)
        folder = MagicMock(spec=FileRecord, external_record_id="bucket/a", is_file=False)
        file = MagicMock(spec=FileRecord, external_record_id="bucket/notes", is_file=True)

        await connector.reindex_records([folder, file])

        assert [c.args[1] for c in connector._check_and_fetch_updated_record.await_args_list] == [file]
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once_with([file])
