"""Full coverage tests for app.connectors.sources.s3.base_connector."""

import logging
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import MimeTypes, ProgressStatus
from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.base.sync_point.sync_point import FailedItems
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterOption,
    FilterOptionsResponse,
    IndexingFilterKey,
)
from app.connectors.sources.s3.base_connector import (
    S3CompatibleBaseConnector,
    S3CompatibleDataSourceEntitiesProcessor,
    get_file_extension,
    get_folder_path_segments_from_key,
    get_mimetype_for_s3,
    get_parent_path_for_s3,
    get_parent_path_from_key,
    get_parent_weburl_for_s3,
    make_s3_composite_revision,
    parse_parent_external_id,
)
from app.connectors.sources.s3.connector import S3Connector
from app.models.entities import FileRecord, Record, RecordType, User
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.notification.types import NotificationType


@pytest.fixture()
def mock_logger():
    return logging.getLogger("test.s3.full")


@pytest.fixture()
def mock_dep():
    proc = MagicMock()
    proc.org_id = "org-1"
    proc.on_new_app_users = AsyncMock()
    proc.on_new_record_groups = AsyncMock()
    proc.on_new_records = AsyncMock()
    proc.get_records_in_record_group = AsyncMock(return_value=[])
    proc.on_record_deleted = AsyncMock()
    proc.get_all_active_users = AsyncMock(return_value=[])
    proc.reindex_existing_records = AsyncMock()
    u = User(
        email="user@test.com",
        org_id="org-1",
        source_user_id="test-user-id",
        full_name="Test User",
    )
    proc.get_user_by_user_id = AsyncMock(return_value=u)
    proc.get_record_by_external_id = AsyncMock(return_value=None)
    proc.get_record_by_external_revision_id = AsyncMock(return_value=None)
    proc.delete_parent_child_edge_to_record = AsyncMock()
    return proc


@pytest.fixture()
def mock_dsp():
    provider = MagicMock()
    mock_tx = MagicMock()
    mock_tx.get_record_by_external_id = AsyncMock(return_value=None)
    mock_tx.get_record_by_external_revision_id = AsyncMock(return_value=None)
    mock_tx.get_user_by_id = AsyncMock(return_value={"email": "user@test.com"})
    mock_tx.get_user_by_user_id = AsyncMock(return_value={"email": "user@test.com"})
    mock_tx.delete_parent_child_edge_to_record = AsyncMock(return_value=0)
    mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
    mock_tx.__aexit__ = AsyncMock(return_value=None)
    provider.transaction.return_value = mock_tx
    return provider


@pytest.fixture()
def mock_cs():
    svc = AsyncMock()
    svc.get_config = AsyncMock(return_value={
        "auth": {
            "accessKey": "AKIAIOSFODNN7EXAMPLE",
            "secretKey": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        },
        "scope": "TEAM",
    })
    return svc


@pytest.fixture()
def connector(mock_logger, mock_dep, mock_dsp, mock_cs):
    with patch("app.connectors.sources.s3.connector.S3App"):
        c = S3Connector(
            logger=mock_logger,
            data_entities_processor=mock_dep,
            data_store_provider=mock_dsp,
            config_service=mock_cs,
            connector_id="s3-conn-1",
            scope="personal",
            created_by="test-user-id",
        )
    return c


def _resp(success=True, data=None, error=None, status_code=None):
    r = MagicMock()
    r.success = success
    r.data = data
    r.error = error
    r.status_code = status_code
    return r


def _record(**overrides):
    defaults = {
        "id": "rec-1",
        "record_name": "file.txt",
        "external_record_group_id": "mybucket",
        "external_record_id": "mybucket/path/file.txt",
        "external_revision_id": "mybucket/abc123",
        "version": 0,
        "source_created_at": 1000,
        "source_updated_at": 2000,
        "mime_type": "text/plain",
    }
    defaults.update(overrides)
    rec = MagicMock(spec=Record)
    for k, v in defaults.items():
        setattr(rec, k, v)
    return rec


def _file_record(**overrides):
    defaults = {
        "id": "rec-1",
        "record_name": "file.txt",
        "external_record_group_id": "mybucket",
        "external_record_id": "mybucket/path/file.txt",
        "external_revision_id": "mybucket/abc123",
        "version": 0,
        "source_created_at": 1000,
        "source_updated_at": 2000,
        "mime_type": "text/plain",
        "is_file": True,
    }
    defaults.update(overrides)
    rec = MagicMock(spec=FileRecord)
    for k, v in defaults.items():
        setattr(rec, k, v)
    return rec


class TestHelperFunctions:
    def test_get_file_extension_dotless(self):
        assert get_file_extension("no-ext") is None

    def test_get_file_extension_single_dot(self):
        assert get_file_extension(".hidden") == "hidden"

    def test_get_file_extension_multiple_dots(self):
        assert get_file_extension("archive.tar.gz") == "gz"

    def test_get_parent_path_leading_slash(self):
        assert get_parent_path_from_key("/a/b/file.txt") == "a/b"

    def test_get_parent_path_only_slashes(self):
        assert get_parent_path_from_key("///") is None

    def test_get_parent_path_single_component_with_trailing(self):
        assert get_parent_path_from_key("single/") is None

    def test_folder_segments_trailing_slash(self):
        assert get_folder_path_segments_from_key("a/b/c/") == ["a", "a/b"]

    def test_folder_segments_leading_trailing_slashes(self):
        assert get_folder_path_segments_from_key("/a/b/") == ["a"]

    def test_get_parent_weburl_path_without_trailing_slash(self):
        url = get_parent_weburl_for_s3("bucket/folder")
        assert "prefix=folder/" in url

    def test_get_parent_weburl_path_with_trailing_slash(self):
        url = get_parent_weburl_for_s3("bucket/folder/")
        assert "prefix=folder/" in url

    def test_get_parent_weburl_leading_slash_in_path(self):
        url = get_parent_weburl_for_s3("bucket//subfolder")
        assert "prefix=subfolder/" in url

    def test_get_parent_path_for_s3_with_trailing_slash(self):
        assert get_parent_path_for_s3("bucket/dir/") == "dir/"

    def test_get_parent_path_for_s3_no_trailing_slash(self):
        assert get_parent_path_for_s3("bucket/dir") == "dir/"

    def test_parse_parent_external_id_empty_path(self):
        bucket, path = parse_parent_external_id("bucket/")
        assert bucket == "bucket"
        assert path == ""

    def test_composite_revision_empty_etag_string(self):
        assert make_s3_composite_revision("b", "k", "") == "b/k|"

    def test_get_mimetype_known_extension(self):
        assert get_mimetype_for_s3("report.pdf") == MimeTypes.PDF.value

    def test_get_mimetype_unknown_extension(self):
        assert get_mimetype_for_s3("file.xyzabc") == MimeTypes.BIN.value

    def test_get_mimetype_no_extension(self):
        assert get_mimetype_for_s3("Makefile") == MimeTypes.BIN.value

    def test_get_mimetype_html(self):
        result = get_mimetype_for_s3("index.html")
        assert result != MimeTypes.FOLDER.value


class TestCreateS3Permissions:
    @pytest.mark.asyncio
    async def test_team_scope(self, connector):
        connector.scope = ConnectorScope.TEAM.value
        perms = await connector._create_s3_permissions("bucket", "key")
        assert perms == []

    @pytest.mark.asyncio
    async def test_personal_scope_with_creator(self, connector, mock_dsp):
        connector.scope = ConnectorScope.PERSONAL.value
        connector.created_by = "user-1"
        perms = await connector._create_s3_permissions("bucket", "key")
        assert perms == []

    @pytest.mark.asyncio
    async def test_personal_scope_no_creator(self, connector):
        connector.scope = ConnectorScope.PERSONAL.value
        connector.created_by = None
        perms = await connector._create_s3_permissions("bucket", "key")
        assert perms == []

    @pytest.mark.asyncio
    async def test_personal_scope_creator_lookup_fails(self, connector, mock_dsp):
        connector.scope = ConnectorScope.PERSONAL.value
        connector.created_by = "user-1"
        connector.data_entities_processor.get_user_by_user_id = AsyncMock(side_effect=Exception("DB error"))
        perms = await connector._create_s3_permissions("bucket", "key")
        assert perms == []

    @pytest.mark.asyncio
    async def test_personal_scope_user_no_email(self, connector, mock_dsp):
        connector.scope = ConnectorScope.PERSONAL.value
        connector.created_by = "user-1"
        u_no_email = MagicMock()
        u_no_email.email = ""
        connector.data_entities_processor.get_user_by_user_id = AsyncMock(return_value=u_no_email)
        perms = await connector._create_s3_permissions("bucket", "key")
        assert perms == []


class TestTestConnectionAndAccess:
    @pytest.mark.asyncio
    async def test_no_data_source(self, connector):
        connector.data_source = None
        assert await connector.test_connection_and_access() is False

    @pytest.mark.asyncio
    async def test_success(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=_resp(True, {"Buckets": []}))
        assert await connector.test_connection_and_access() is True

    @pytest.mark.asyncio
    async def test_failure(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=_resp(False, error="denied"))
        from app.connectors.core.base.connector.connector_service import (
            ConnectorInitError,
        )

        with pytest.raises(ConnectorInitError, match="denied"):
            await connector.test_connection_and_access()

    @pytest.mark.asyncio
    async def test_exception(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(side_effect=Exception("timeout"))
        with pytest.raises(ConnectorInitError, match="could not check access"):
            await connector.test_connection_and_access()


class TestGetSignedUrl:
    @pytest.mark.asyncio
    async def test_no_data_source(self, connector):
        connector.data_source = None
        rec = _record()
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(rec)
        assert exc_info.value.status_code == 409

    @pytest.mark.asyncio
    async def test_no_bucket_name(self, connector):
        connector.data_source = MagicMock()
        rec = _record(external_record_group_id=None)
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(rec)
        assert exc_info.value.status_code == 422

    @pytest.mark.asyncio
    async def test_no_external_record_id(self, connector):
        connector.data_source = MagicMock()
        rec = _record(external_record_id=None)
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(rec)
        assert exc_info.value.status_code == 422

    @pytest.mark.asyncio
    async def test_success(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_presigned_url = AsyncMock(
            return_value=_resp(True, "https://presigned.url/file")
        )
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        rec = _record()
        result = await connector.get_signed_url(rec)
        assert result == "https://presigned.url/file"

    @pytest.mark.asyncio
    async def test_key_without_bucket_prefix(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_presigned_url = AsyncMock(
            return_value=_resp(True, "https://url")
        )
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        rec = _record(external_record_id="/path/file.txt")
        result = await connector.get_signed_url(rec)
        assert result == "https://url"

    @pytest.mark.asyncio
    async def test_access_denied(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_presigned_url = AsyncMock(
            return_value=_resp(False, error="AccessDenied: not authorized", status_code=403)
        )
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        rec = _record()
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(rec)
        assert exc_info.value.status_code == 403

    @pytest.mark.asyncio
    async def test_no_such_key(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_presigned_url = AsyncMock(
            return_value=_resp(False, error="NoSuchKey", status_code=404)
        )
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        rec = _record()
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(rec)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_generic_error(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_presigned_url = AsyncMock(
            return_value=_resp(False, error="InternalError")
        )
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        rec = _record()
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(rec)
        assert exc_info.value.status_code == 500

    @pytest.mark.asyncio
    async def test_exception(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.generate_presigned_url = AsyncMock(side_effect=Exception("boom"))
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        rec = _record()
        with pytest.raises(HTTPException) as exc_info:
            await connector.get_signed_url(rec)
        assert exc_info.value.status_code == 500


class TestStreamRecord:
    @pytest.mark.asyncio
    async def test_folder_raises(self, connector):
        rec = _file_record(is_file=False)
        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(rec)
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_no_signed_url_raises(self, connector):
        connector.get_signed_url = AsyncMock(return_value=None)
        rec = _file_record(is_file=True)
        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(rec)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.create_stream_record_response")
    @patch("app.connectors.sources.s3.base_connector.stream_content")
    async def test_success(self, mock_stream, mock_create, connector):
        connector.get_signed_url = AsyncMock(return_value="https://signed.url")
        mock_create.return_value = MagicMock()
        rec = _file_record(is_file=True, mime_type="text/plain")
        result = await connector.stream_record(rec)
        mock_create.assert_called_once()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.create_stream_record_response")
    @patch("app.connectors.sources.s3.base_connector.stream_content")
    async def test_no_mime_type(self, mock_stream, mock_create, connector):
        connector.get_signed_url = AsyncMock(return_value="https://signed.url")
        mock_create.return_value = MagicMock()
        rec = _file_record(is_file=True, mime_type=None)
        await connector.stream_record(rec)
        call_kwargs = mock_create.call_args
        assert "application/octet-stream" in str(call_kwargs)


class TestCleanup:
    @pytest.mark.asyncio
    async def test_cleanup_clears_data_source(self, connector):
        connector.data_source = MagicMock()
        await connector.cleanup()
        assert connector.data_source is None


class TestGetFilterOptions:
    @pytest.mark.asyncio
    async def test_buckets_key(self, connector):
        connector._get_bucket_options = AsyncMock(
            return_value=FilterOptionsResponse(success=True, options=[], page=1, limit=20, has_more=False)
        )
        result = await connector.get_filter_options("buckets")
        assert result.success is True

    @pytest.mark.asyncio
    async def test_unsupported_key(self, connector):
        with pytest.raises(ValueError, match="Unsupported filter key"):
            await connector.get_filter_options("unsupported")


class TestGetBucketOptions:
    @pytest.mark.asyncio
    async def test_no_data_source(self, connector):
        connector.data_source = None
        result = await connector._get_bucket_options(1, 20, None)
        assert result.success is False

    @pytest.mark.asyncio
    async def test_list_failure(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=_resp(False, error="denied"))
        result = await connector._get_bucket_options(1, 20, None)
        assert result.success is False

    @pytest.mark.asyncio
    async def test_empty_buckets(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=_resp(True, {"Buckets": []}))
        result = await connector._get_bucket_options(1, 20, None)
        assert result.success is True
        assert result.options == []

    @pytest.mark.asyncio
    async def test_with_buckets(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(
            return_value=_resp(True, {"Buckets": [{"Name": "b1"}, {"Name": "b2"}, {"Name": "b3"}]})
        )
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        result = await connector._get_bucket_options(1, 20, None)
        assert result.success is True
        assert len(result.options) == 3

    @pytest.mark.asyncio
    async def test_search_filter(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(
            return_value=_resp(True, {"Buckets": [{"Name": "prod-data"}, {"Name": "staging-data"}, {"Name": "dev-logs"}]})
        )
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        # Search is the store's own Prefix; a store that ignores it is filtered the same way here.
        result = await connector._get_bucket_options(1, 20, "prod")
        assert [o.id for o in result.options] == ["prod-data"]

    @pytest.mark.asyncio
    async def test_pagination(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(
            return_value=_resp(True, {"Buckets": [{"Name": f"b{i}"} for i in range(5)]})
        )
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        result = await connector._get_bucket_options(1, 2, None)
        assert len(result.options) == 2
        assert result.has_more is True

        result2 = await connector._get_bucket_options(2, 2, None)
        assert len(result2.options) == 2
        assert result2.has_more is True

        result3 = await connector._get_bucket_options(3, 2, None)
        assert len(result3.options) == 1
        assert result3.has_more is False

    @pytest.mark.asyncio
    async def test_exception(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(side_effect=Exception("oops"))
        result = await connector._get_bucket_options(1, 20, None)
        assert result.success is False

    @pytest.mark.asyncio
    async def test_no_buckets_key_in_data(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=_resp(True, {"Other": []}))
        result = await connector._get_bucket_options(1, 20, None)
        # A ListBuckets answer without a bucket list is broken, not an empty account (PP-117).
        assert result.success is False
        assert "no bucket list" in result.message


class TestHandleWebhookNotification:
    def test_raises_not_implemented(self, connector):
        with pytest.raises(NotImplementedError):
            connector.handle_webhook_notification({})


class TestReindexRecords:
    @pytest.mark.asyncio
    async def test_empty_records(self, connector, mock_dep):
        await connector.reindex_records([])

    @pytest.mark.asyncio
    async def test_with_updated_records(self, connector, mock_dep):
        connector.data_source = MagicMock()
        rec = _record()
        connector._check_and_fetch_updated_record = AsyncMock(
            return_value=(_file_record(), [])
        )
        await connector.reindex_records([rec])
        mock_dep.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_with_non_updated_records(self, connector, mock_dep):
        connector.data_source = MagicMock()
        rec = _record()
        connector._check_and_fetch_updated_record = AsyncMock(return_value=None)
        await connector.reindex_records([rec])
        mock_dep.reindex_existing_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_mixed_records(self, connector, mock_dep):
        connector.data_source = MagicMock()
        rec_updated = _record(id="u1")
        rec_not_updated = _record(id="u2")

        async def side_effect(org_id, record):
            if record.id == "u1":
                return (_file_record(), [])
            return None

        connector._check_and_fetch_updated_record = AsyncMock(side_effect=side_effect)
        await connector.reindex_records([rec_updated, rec_not_updated])
        mock_dep.on_new_records.assert_awaited_once()
        mock_dep.reindex_existing_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_not_initialized(self, connector):
        connector.data_source = None
        rec = _record()
        with pytest.raises(Exception, match="not initialized"):
            await connector.reindex_records([rec])

    @pytest.mark.asyncio
    async def test_record_check_exception(self, connector, mock_dep):
        connector.data_source = MagicMock()
        rec = _record()
        connector._check_and_fetch_updated_record = AsyncMock(side_effect=Exception("fail"))
        await connector.reindex_records([rec])


class TestCheckAndFetchUpdatedRecord:
    @pytest.mark.asyncio
    async def test_missing_bucket(self, connector):
        connector.data_source = MagicMock()
        rec = _record(external_record_group_id=None)
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is None

    @pytest.mark.asyncio
    async def test_missing_external_record_id(self, connector):
        connector.data_source = MagicMock()
        rec = _record(external_record_id=None)
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_normalized_key(self, connector):
        connector.data_source = MagicMock()
        rec = _record(external_record_id="mybucket/")
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is None

    @pytest.mark.asyncio
    async def test_head_object_failure(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.head_object = AsyncMock(return_value=_resp(False, error="Not found"))
        rec = _record()
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is None

    @pytest.mark.asyncio
    async def test_head_object_no_metadata(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.head_object = AsyncMock(return_value=_resp(True, None))
        rec = _record()
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is None

    @pytest.mark.asyncio
    async def test_revision_unchanged(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.head_object = AsyncMock(
            return_value=_resp(True, {"ETag": '"abc123"', "LastModified": datetime.now(timezone.utc)})
        )
        rec = _record(external_revision_id="mybucket/abc123")
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is None

    @pytest.mark.asyncio
    async def test_revision_changed(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.head_object = AsyncMock(
            return_value=_resp(True, {
                "ETag": '"newtag"',
                "LastModified": datetime.now(timezone.utc),
                "ContentLength": 2048,
            })
        )
        connector._create_s3_permissions = AsyncMock(return_value=[])
        rec = _record(external_revision_id="mybucket/oldtag")
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is not None
        updated_rec, perms = result
        # The processor bumps the stored version, and only when the revision changed.
        assert updated_rec.version == 0

    @pytest.mark.asyncio
    async def test_key_without_bucket_prefix(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.head_object = AsyncMock(
            return_value=_resp(True, {
                "ETag": '"newtag"',
                "LastModified": datetime.now(timezone.utc),
                "ContentLength": 512,
            })
        )
        connector._create_s3_permissions = AsyncMock(return_value=[])
        rec = _record(external_record_id="/path/file.txt", external_revision_id="mybucket/old")
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is not None

    @pytest.mark.asyncio
    async def test_non_datetime_last_modified(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.head_object = AsyncMock(
            return_value=_resp(True, {
                "ETag": '"newtag"',
                "LastModified": "not-a-datetime",
                "ContentLength": 512,
            })
        )
        connector._create_s3_permissions = AsyncMock(return_value=[])
        rec = _record(external_revision_id="mybucket/old")
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is not None

    @pytest.mark.asyncio
    async def test_no_last_modified(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.head_object = AsyncMock(
            return_value=_resp(True, {"ETag": '"newtag"'})
        )
        connector._create_s3_permissions = AsyncMock(return_value=[])
        rec = _record(external_revision_id="mybucket/old")
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is not None

    @pytest.mark.asyncio
    async def test_exception(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.head_object = AsyncMock(side_effect=Exception("boom"))
        rec = _record()
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is None

    @pytest.mark.asyncio
    async def test_root_level_file(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.head_object = AsyncMock(
            return_value=_resp(True, {
                "ETag": '"newtag"',
                "LastModified": datetime.now(timezone.utc),
                "ContentLength": 100,
            })
        )
        connector._create_s3_permissions = AsyncMock(return_value=[])
        rec = _record(
            external_record_id="mybucket/file.txt",
            external_revision_id="mybucket/old",
        )
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is not None
        updated_rec, _ = result
        assert updated_rec.parent_external_record_id is None

    @pytest.mark.asyncio
    async def test_indexing_filter_off(self, connector):
        connector.data_source = MagicMock()
        connector.data_source.head_object = AsyncMock(
            return_value=_resp(True, {
                "ETag": '"newtag"',
                "LastModified": datetime.now(timezone.utc),
                "ContentLength": 100,
            })
        )
        connector._create_s3_permissions = AsyncMock(return_value=[])
        mock_idx = MagicMock()
        mock_idx.is_enabled = MagicMock(return_value=False)
        mock_idx.__bool__ = MagicMock(return_value=True)
        connector.indexing_filters = mock_idx
        rec = _record(external_revision_id="mybucket/old")
        result = await connector._check_and_fetch_updated_record("org-1", rec)
        assert result is not None
        updated_rec, _ = result
        assert updated_rec.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestRunIncrementalSync:
    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.load_connector_filters", new_callable=AsyncMock)
    async def test_not_initialized(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = None
        with pytest.raises(ConnectionError):
            await connector.run_incremental_sync()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.load_connector_filters", new_callable=AsyncMock)
    async def test_with_configured_bucket(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = "mybucket"
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        connector._sync_bucket = AsyncMock()
        await connector.run_incremental_sync()
        connector._sync_bucket.assert_awaited_once_with("mybucket")

    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.load_connector_filters", new_callable=AsyncMock)
    async def test_list_buckets(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(
            return_value=_resp(True, {"Buckets": [{"Name": "a"}, {"Name": "b"}]})
        )
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        connector._sync_bucket = AsyncMock()
        await connector.run_incremental_sync()
        assert connector._sync_bucket.await_count == 2

    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.load_connector_filters", new_callable=AsyncMock)
    async def test_no_buckets_found(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(
            return_value=_resp(True, {"Buckets": []})
        )
        await connector.run_incremental_sync()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.load_connector_filters", new_callable=AsyncMock)
    async def test_bucket_sync_error_continues(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.bucket_name = "mybucket"
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        connector._sync_bucket = AsyncMock(side_effect=Exception("sync failed"))
        # Records may not have been saved, so the run fails once every bucket was tried.
        with pytest.raises(RuntimeError, match="sync failed"):
            await connector.run_incremental_sync()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.load_connector_filters", new_callable=AsyncMock)
    async def test_with_bucket_filter(self, mock_filters, connector):
        mock_filter = MagicMock()
        mock_filter.value = ["filtered-bucket"]
        fc = MagicMock(spec=FilterCollection)
        fc.get = MagicMock(return_value=mock_filter)
        mock_filters.return_value = (fc, FilterCollection())
        connector.data_source = MagicMock()
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        connector._sync_bucket = AsyncMock()
        await connector.run_incremental_sync()
        connector._sync_bucket.assert_awaited_once_with("filtered-bucket")

    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.load_connector_filters", new_callable=AsyncMock)
    async def test_list_buckets_failure(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=_resp(False, error="denied"))
        with pytest.raises(ConnectionError, match="denied"):
            await connector.run_incremental_sync()


class TestSyncBucket:
    @pytest.mark.asyncio
    async def test_not_initialized(self, connector):
        connector.data_source = None
        with pytest.raises(ConnectionError):
            await connector._sync_bucket("mybucket")

    @pytest.mark.asyncio
    async def test_access_denied(self, connector):
        connector.data_source = MagicMock()
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_resp(False, error="AccessDenied: not authorized")
        )
        await connector._sync_bucket("mybucket")

    @pytest.mark.asyncio
    async def test_generic_list_error(self, connector):
        connector.data_source = MagicMock()
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_resp(False, error="InternalServerError")
        )
        await connector._sync_bucket("mybucket")

    @pytest.mark.asyncio
    async def test_no_contents(self, connector):
        connector.data_source = MagicMock()
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_resp(True, {})
        )
        await connector._sync_bucket("mybucket")

    @pytest.mark.asyncio
    async def test_processes_objects(self, connector, mock_dep):
        connector.data_source = MagicMock()
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        now = datetime.now(timezone.utc)
        connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_resp(True, {
                "Contents": [
                    {"Key": "file.txt", "LastModified": now, "ETag": '"e1"', "Size": 100},
                ],
                "IsTruncated": False,
            })
        )
        connector._process_s3_object = AsyncMock(return_value=(_file_record(), []))
        connector._ensure_parent_folders_exist = AsyncMock()
        await connector._sync_bucket("mybucket")
        mock_dep.on_new_records.assert_awaited()

    @pytest.mark.asyncio
    async def test_file_extension_filter_list(self, connector, mock_dep):
        connector.data_source = MagicMock()
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        now = datetime.now(timezone.utc)
        connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_resp(True, {
                "Contents": [
                    {"Key": "doc.pdf", "LastModified": now, "ETag": '"e1"', "Size": 100},
                    {"Key": "img.jpg", "LastModified": now, "ETag": '"e2"', "Size": 200},
                ],
                "IsTruncated": False,
            })
        )
        mock_ext_filter = MagicMock()
        mock_ext_filter.is_empty.return_value = False
        mock_ext_filter.value = ["pdf"]
        mock_ext_filter.operator_value = "in"
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: mock_ext_filter if k == "file_extensions" else None)
        connector.sync_filters.__bool__ = MagicMock(return_value=True)
        connector._process_s3_object = AsyncMock(return_value=(_file_record(), []))
        connector._ensure_parent_folders_exist = AsyncMock()
        await connector._sync_bucket("mybucket")

    @pytest.mark.asyncio
    async def test_file_extension_filter_string(self, connector, mock_dep):
        connector.data_source = MagicMock()
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        now = datetime.now(timezone.utc)
        connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_resp(True, {
                "Contents": [{"Key": "doc.pdf", "LastModified": now, "ETag": '"e1"', "Size": 100}],
                "IsTruncated": False,
            })
        )
        mock_ext_filter = MagicMock()
        mock_ext_filter.is_empty.return_value = False
        mock_ext_filter.value = ".pdf"
        mock_ext_filter.operator_value = "in"
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: mock_ext_filter if k == "file_extensions" else None)
        connector.sync_filters.__bool__ = MagicMock(return_value=True)
        connector._process_s3_object = AsyncMock(return_value=(_file_record(), []))
        connector._ensure_parent_folders_exist = AsyncMock()
        await connector._sync_bucket("mybucket")

    @pytest.mark.asyncio
    async def test_pagination_with_continuation(self, connector, mock_dep):
        connector.data_source = MagicMock()
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        now = datetime.now(timezone.utc)
        page1 = _resp(True, {
            "Contents": [{"Key": "file1.txt", "LastModified": now, "ETag": '"e1"', "Size": 10}],
            "IsTruncated": True,
            "NextContinuationToken": "token123",
        })
        page2 = _resp(True, {
            "Contents": [{"Key": "file2.txt", "LastModified": now, "ETag": '"e2"', "Size": 20}],
            "IsTruncated": False,
        })
        connector.data_source.list_objects_v2 = AsyncMock(side_effect=[page1, page2])
        connector._process_s3_object = AsyncMock(return_value=(_file_record(), []))
        connector._ensure_parent_folders_exist = AsyncMock()
        await connector._sync_bucket("mybucket")
        assert connector.data_source.list_objects_v2.await_count == 2

    @pytest.mark.asyncio
    async def test_with_sync_point(self, connector, mock_dep):
        connector.data_source = MagicMock()
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(
            return_value={"continuation_token": "prev-token", "last_sync_time": 1000}
        )
        connector.record_sync_point.update_sync_point = AsyncMock()
        connector.data_source.list_objects_v2 = AsyncMock(return_value=_resp(True, {}))
        await connector._sync_bucket("mybucket")

    @pytest.mark.asyncio
    async def test_process_object_exception_continues(self, connector, mock_dep):
        connector.data_source = MagicMock()
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        now = datetime.now(timezone.utc)
        connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_resp(True, {
                "Contents": [
                    {"Key": "ok.txt", "LastModified": now, "ETag": '"e1"', "Size": 10},
                    {"Key": "fail.txt", "LastModified": now, "ETag": '"e2"', "Size": 20},
                ],
                "IsTruncated": False,
            })
        )
        call_count = 0

        async def _process_side_effect(obj, bucket):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise Exception("process error")
            return (_file_record(), [])

        connector._process_s3_object = AsyncMock(side_effect=_process_side_effect)
        connector._ensure_parent_folders_exist = AsyncMock()
        await connector._sync_bucket("mybucket")

    @pytest.mark.asyncio
    async def test_folder_objects_not_extension_filtered(self, connector, mock_dep):
        connector.data_source = MagicMock()
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        now = datetime.now(timezone.utc)
        connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_resp(True, {
                "Contents": [{"Key": "folder/", "LastModified": now, "ETag": "", "Size": 0}],
                "IsTruncated": False,
            })
        )
        mock_ext_filter = MagicMock()
        mock_ext_filter.is_empty.return_value = False
        mock_ext_filter.value = ["pdf"]
        mock_ext_filter.operator_value = "in"
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: mock_ext_filter if k == "file_extensions" else None)
        connector.sync_filters.__bool__ = MagicMock(return_value=True)
        connector._process_s3_object = AsyncMock(return_value=(_file_record(is_file=False), []))
        await connector._sync_bucket("mybucket")
        connector._process_s3_object.assert_awaited()

    @pytest.mark.asyncio
    async def test_skips_no_extension_file(self, connector, mock_dep):
        connector.data_source = MagicMock()
        connector.record_sync_point = MagicMock()
        connector.record_sync_point.read_sync_point = AsyncMock(return_value=None)
        connector.record_sync_point.update_sync_point = AsyncMock()
        now = datetime.now(timezone.utc)
        connector.data_source.list_objects_v2 = AsyncMock(
            return_value=_resp(True, {
                "Contents": [{"Key": "Makefile", "LastModified": now, "ETag": '"e1"', "Size": 10}],
                "IsTruncated": False,
            })
        )
        mock_ext_filter = MagicMock()
        mock_ext_filter.is_empty.return_value = False
        mock_ext_filter.value = ["pdf"]
        mock_ext_filter.operator_value = "in"
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: mock_ext_filter if k == "file_extensions" else None)
        connector.sync_filters.__bool__ = MagicMock(return_value=True)
        connector._process_s3_object = AsyncMock()
        await connector._sync_bucket("mybucket")
        connector._process_s3_object.assert_not_awaited()


class TestProcessS3ObjectAdvanced:
    @pytest.mark.asyncio
    async def test_slash_only_key(self, connector):
        record, perms = await connector._process_s3_object({"Key": "/"}, "bucket")
        assert record is None

    @pytest.mark.asyncio
    async def test_existing_record_same_revision(self, connector, mock_dsp):
        existing = MagicMock()
        existing.id = "existing-id"
        existing.external_revision_id = "mybucket/abc123"
        existing.external_record_id = "mybucket/path/file.txt"
        existing.version = 2
        existing.source_created_at = 1000
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        connector._create_s3_permissions = AsyncMock(return_value=[])
        now = datetime.now(timezone.utc)
        obj = {"Key": "path/file.txt", "LastModified": now, "ETag": '"abc123"', "Size": 100}
        record, perms = await connector._process_s3_object(obj, "mybucket")
        assert record is not None
        assert record.id == "existing-id"
        # The processor bumps the stored version, and only when the revision changed.
        assert record.version == 0

    @pytest.mark.asyncio
    async def test_move_rename_detection(self, connector, mock_dsp):
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        existing = MagicMock()
        existing.id = "moved-id"
        existing.external_record_group_id = "mybucket"
        existing.external_revision_id = "mybucket/abc123"
        existing.external_record_id = "mybucket/old/path/file.txt"
        existing.version = 1
        existing.source_created_at = 500
        connector.data_entities_processor.get_record_by_external_revision_id = AsyncMock(return_value=existing)
        # The old key is gone from the bucket, so equal content at the new key is a move.
        connector.data_source = MagicMock(head_object=AsyncMock(return_value=MagicMock(success=False, status_code=404, error="404: Not Found")))
        connector.data_entities_processor.delete_parent_child_edge_to_record = AsyncMock()
        connector._create_s3_permissions = AsyncMock(return_value=[])
        now = datetime.now(timezone.utc)
        obj = {"Key": "new/path/file.txt", "LastModified": now, "ETag": '"abc123"', "Size": 100}
        record, perms = await connector._process_s3_object(obj, "mybucket")
        assert record is not None
        assert record.id == "moved-id"
        # The batch saves the move with on_records_moved, which re-points the parent edge itself.
        assert connector._moved_record_ids == {"mybucket": {"moved-id": "mybucket/old/path/file.txt"}}
        connector.data_entities_processor.delete_parent_child_edge_to_record.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_last_modified(self, connector):
        connector._create_s3_permissions = AsyncMock(return_value=[])
        obj = {"Key": "file.txt", "ETag": '"e1"', "Size": 50}
        record, _ = await connector._process_s3_object(obj, "mybucket")
        assert record is not None

    @pytest.mark.asyncio
    async def test_non_datetime_last_modified(self, connector):
        connector._create_s3_permissions = AsyncMock(return_value=[])
        obj = {"Key": "file.txt", "LastModified": "2025-01-01", "ETag": '"e1"', "Size": 50}
        record, _ = await connector._process_s3_object(obj, "mybucket")
        assert record is not None

    @pytest.mark.asyncio
    async def test_root_level_file_no_parent(self, connector):
        connector._create_s3_permissions = AsyncMock(return_value=[])
        now = datetime.now(timezone.utc)
        obj = {"Key": "root-file.txt", "LastModified": now, "ETag": '"e1"', "Size": 50}
        record, _ = await connector._process_s3_object(obj, "mybucket")
        assert record is not None
        assert record.parent_external_record_id is None

    @pytest.mark.asyncio
    async def test_existing_record_missing_etag(self, connector, mock_dsp):
        existing = MagicMock()
        existing.id = "eid"
        existing.external_revision_id = ""
        existing.external_record_id = "mybucket/file.txt"
        existing.version = 0
        existing.source_created_at = 1000
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
        connector._create_s3_permissions = AsyncMock(return_value=[])
        now = datetime.now(timezone.utc)
        obj = {"Key": "file.txt", "LastModified": now, "ETag": "", "Size": 10}
        record, _ = await connector._process_s3_object(obj, "mybucket")
        assert record is not None

    @pytest.mark.asyncio
    async def test_exception_handling(self, connector, mock_dsp):
        connector.data_entities_processor.get_record_by_external_id = AsyncMock(side_effect=Exception("DB error"))
        obj = {"Key": "file.txt", "LastModified": datetime.now(timezone.utc), "ETag": '"e1"', "Size": 10}
        record, perms = await connector._process_s3_object(obj, "mybucket")
        assert record is None

    @pytest.mark.asyncio
    async def test_indexing_filter_auto_off(self, connector):
        connector._create_s3_permissions = AsyncMock(return_value=[])
        mock_idx = MagicMock()
        mock_idx.is_enabled = MagicMock(return_value=False)
        mock_idx.__bool__ = MagicMock(return_value=True)
        connector.indexing_filters = mock_idx
        now = datetime.now(timezone.utc)
        obj = {"Key": "file.txt", "LastModified": now, "ETag": '"e1"', "Size": 10}
        record, _ = await connector._process_s3_object(obj, "mybucket")
        assert record is not None
        assert record.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


class TestGetDateFiltersWithValues:
    def test_the_created_filter_is_ignored(self, connector) -> None:
        mock_modified = MagicMock()
        mock_modified.is_empty.return_value = False
        mock_modified.get_datetime_iso.return_value = ("2025-01-01T00:00:00", "2025-06-01T00:00:00")
        mock_created = MagicMock()
        mock_created.is_empty.return_value = False
        mock_created.get_datetime_iso.return_value = ("2025-02-01T00:00:00", "2025-05-01T00:00:00")
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: {
            "modified": mock_modified,
            "created": mock_created,
        }.get(k))
        ma, mb = connector._get_date_filters()
        assert ma is not None
        assert mb is not None

    def test_partial_modified_after_only(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = False
        mock_filter.get_datetime_iso.return_value = ("2025-03-01T00:00:00", None)
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(side_effect=lambda k: mock_filter if k == "modified" else None)
        ma, mb = connector._get_date_filters()
        assert ma is not None
        assert mb is None

    def test_filter_is_empty(self, connector):
        mock_filter = MagicMock()
        mock_filter.is_empty.return_value = True
        connector.sync_filters = MagicMock()
        connector.sync_filters.get = MagicMock(return_value=mock_filter)
        ma, mb = connector._get_date_filters()
        assert all(x is None for x in (ma, mb))


class TestRunSyncAdvanced:
    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.load_connector_filters", new_callable=AsyncMock)
    async def test_with_bucket_filter(self, mock_filters, connector, mock_dep):
        mock_filter = MagicMock()
        mock_filter.value = ["selected-bucket"]
        fc = MagicMock(spec=FilterCollection)
        fc.get = MagicMock(return_value=mock_filter)
        mock_filters.return_value = (fc, FilterCollection())
        connector.data_source = MagicMock()
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        connector._create_record_groups_for_buckets = AsyncMock()
        connector._sync_bucket = AsyncMock()
        await connector.run_sync()
        connector._sync_bucket.assert_awaited_once_with("selected-bucket")

    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.load_connector_filters", new_callable=AsyncMock)
    @pytest.mark.parametrize("answer", [_resp(False, error="denied"), _resp(True, {}), _resp(True, None)])
    async def test_a_failed_bucket_list_fails_the_sync(self, mock_filters, connector, answer) -> None:
        # PP-117: the sync used to finish as if it had succeeded.
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=answer)
        connector.notify = AsyncMock()
        connector._sync_bucket = AsyncMock()

        with pytest.raises(ConnectionError, match="Failed to list"):
            await connector.run_sync()

        connector.notify.assert_awaited_once()
        assert connector.notify.await_args.kwargs["type"] == NotificationType.CONNECTOR_SYNC_ERROR
        connector._sync_bucket.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.load_connector_filters", new_callable=AsyncMock)
    async def test_an_account_without_buckets_finishes_cleanly(self, mock_filters, connector) -> None:
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(return_value=_resp(True, {"Buckets": []}))
        connector.notify = AsyncMock()

        await connector.run_sync()

        connector.notify.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.connectors.sources.s3.base_connector.load_connector_filters", new_callable=AsyncMock)
    async def test_none_bucket_skipped(self, mock_filters, connector):
        mock_filters.return_value = (FilterCollection(), FilterCollection())
        connector.data_source = MagicMock()
        connector.data_source.list_buckets = AsyncMock(
            return_value=_resp(True, {"Buckets": [{"Name": None}, {"Name": "valid"}]})
        )
        connector._get_bucket_region = AsyncMock(return_value="us-east-1")
        connector._create_record_groups_for_buckets = AsyncMock()
        connector._sync_bucket = AsyncMock()
        await connector.run_sync()
        connector._sync_bucket.assert_awaited_once_with("valid")


class TestEntitiesProcessorEdge:
    def test_default_parent_url_generator(self, mock_logger, mock_dsp, mock_cs):
        proc = S3CompatibleDataSourceEntitiesProcessor(
            logger=mock_logger, data_store_provider=mock_dsp, config_service=mock_cs,
        )
        url = proc.parent_url_generator("mybucket/folder")
        assert "s3.console.aws.amazon.com" in url


def _folder_filter(values, exclude=False):
    from app.connectors.core.registry.filters import Filter, FilterType, ListOperator

    operator = ListOperator.NOT_IN if exclude else ListOperator.IN
    return FilterCollection(filters=[Filter(key="folder_paths", value=values, type=FilterType.LIST, operator=operator)])


def _in_memory_sync_points():
    saved = {}
    sync_points = MagicMock()
    sync_points.saved = saved
    sync_points.read_sync_point = AsyncMock(side_effect=lambda key: saved.get(key))
    sync_points.update_sync_point = AsyncMock(side_effect=lambda key, data: saved.setdefault(key, {}).update(data))
    return sync_points


def _out_of_scope_record():
    return MagicMock(id="r1", external_record_id="b1/other/x.pdf", mime_type="application/pdf")


class TestFolderFilter:
    """The "Folders" sync filter: only the chosen folders are listed and synced."""

    @staticmethod
    def _prepare(connector, objects_by_prefix):
        prefixes = []

        async def list_objects_v2(**kwargs):
            prefixes.append(kwargs.get("Prefix"))
            contents = objects_by_prefix.get(kwargs.get("Prefix"), [])
            return _resp(True, {"Contents": [{"Key": k} for k in contents], "IsTruncated": False})

        connector.data_source = MagicMock()
        connector.data_source.list_objects_v2 = list_objects_v2
        connector.record_sync_point = _in_memory_sync_points()
        connector._process_s3_object = AsyncMock(return_value=(None, []))
        connector._ensure_parent_folders_exist = AsyncMock()
        connector.data_entities_processor.get_records_in_record_group = AsyncMock(return_value=[])
        return prefixes

    @staticmethod
    def _processed(connector):
        return [c.args[0]["Key"] for c in connector._process_s3_object.await_args_list]

    @pytest.mark.asyncio
    async def test_include_lists_only_the_chosen_folder(self, connector):
        connector.sync_filters = _folder_filter(["reports"])
        prefixes = self._prepare(connector, {"reports/": ["reports/a.pdf", "reports/2026/b.pdf"]})

        await connector._sync_bucket("b1")

        # "/" first: one look for keys spelled with a leading slash.
        assert prefixes == ["/", "reports/"]
        assert self._processed(connector) == ["reports/a.pdf", "reports/2026/b.pdf"]
        # Each sync reads the bucket's records before listing and again to find deletions;
        # the first sync with this scope also cleans up what it leaves out.
        reads = connector.data_entities_processor.get_records_in_record_group.await_args_list
        assert [c.args for c in reads] == [(connector.connector_id, "b1", 500, None)] * 3
        assert all(c.kwargs == {"visibility": RecordVisibility.ALL} for c in reads)

    @pytest.mark.asyncio
    async def test_exclude_lists_everything_and_skips_the_folder(self, connector):
        connector.sync_filters = _folder_filter(["tmp"], exclude=True)
        prefixes = self._prepare(connector, {None: ["a.pdf", "tmp/cache.bin", "tmpfile.txt"]})

        await connector._sync_bucket("b1")

        assert prefixes == [None]
        assert self._processed(connector) == ["a.pdf", "tmpfile.txt"]

    @pytest.mark.asyncio
    async def test_a_listing_error_still_cleans_up_but_saves_no_checkpoint(self, connector):
        # Keys are listed by name, not time: a checkpoint after a partial listing
        # would skip the older keys it never reached.
        self._page_then_listing_error(connector, (MagicMock(), []))

        await connector._sync_bucket("b1")

        assert self._processed(connector) == ["b.pdf"]
        saved = connector.record_sync_point.saved
        assert not any("last_sync_time" in v for v in saved.values())
        assert saved["FILE/bucket/b1"]["continuation_token"] == "t1"
        # The resumed run bookmarks by the start of the listing it resumes.
        assert isinstance(saved["FILE/bucket/b1"]["listing_started_at"], int)
        # The read before listing and the scope cleanup; the failed listing looks for no deletions.
        assert connector.data_entities_processor.get_records_in_record_group.await_count == 2
        connector.data_entities_processor.on_record_deleted.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_object_clears_the_resume_token(self, connector):
        # Resuming from the token would skip page one, where the failed object is.
        self._page_then_listing_error(connector, (None, []))

        await connector._sync_bucket("b1")

        saved = connector.record_sync_point.saved["FILE/bucket/b1"]
        assert saved["continuation_token"] is None
        assert "last_sync_time" not in saved

    def _page_then_listing_error(self, connector, processed):
        connector.sync_filters = _folder_filter(["tmp"], exclude=True)
        self._prepare(connector, {})
        connector._process_s3_object = AsyncMock(return_value=processed)
        connector.data_entities_processor.on_new_records = AsyncMock()
        pages = iter([
            _resp(True, {
                "Contents": [{"Key": "b.pdf", "LastModified": datetime(2026, 1, 2, tzinfo=timezone.utc)}],
                "IsTruncated": True,
                "NextContinuationToken": "t1",
            }),
            RuntimeError("network"),
        ])

        async def listing(**kwargs):
            page = next(pages)
            if isinstance(page, Exception):
                raise page
            return page

        connector.data_source.list_objects_v2 = listing

    @pytest.mark.asyncio
    async def test_an_already_cleaned_scope_is_not_scanned_again(self, connector):
        connector.sync_filters = _folder_filter(["reports"])
        self._prepare(connector, {"reports/": []})

        await connector._sync_bucket("b1")
        await connector._sync_bucket("b1")

        # Two reads per sync; the unchanged scope is cleaned up once.
        assert connector.data_entities_processor.get_records_in_record_group.await_count == 5

    @pytest.mark.asyncio
    async def test_a_failed_cleanup_is_retried_next_sync(self, connector):
        connector.sync_filters = _folder_filter(["reports"])
        self._prepare(connector, {"reports/": []})
        processor = connector.data_entities_processor
        processor.get_records_in_record_group = AsyncMock(side_effect=lambda *a, **kw: [_out_of_scope_record()])
        processor.on_record_deleted = AsyncMock(side_effect=[Exception("graph down"), None])

        await connector._sync_bucket("b1")
        await connector._sync_bucket("b1")
        await connector._sync_bucket("b1")

        assert processor.on_record_deleted.await_count == 2
        # Two reads per sync, plus a scope cleanup until one succeeds.
        assert processor.get_records_in_record_group.await_count == 8

    @pytest.mark.asyncio
    async def test_a_changed_scope_is_cleaned_again(self, connector):
        self._prepare(connector, {"reports/": [], "docs/": []})
        connector.sync_filters = _folder_filter(["reports"])
        await connector._sync_bucket("b1")
        connector.sync_filters = _folder_filter(["docs"])
        await connector._sync_bucket("b1")

        # Two reads per sync, and each new scope is cleaned up.
        assert connector.data_entities_processor.get_records_in_record_group.await_count == 6

    @pytest.mark.asyncio
    async def test_no_filter_syncs_everything_and_removes_nothing(self, connector):
        connector.sync_filters = FilterCollection()
        prefixes = self._prepare(connector, {None: ["a.pdf"]})

        await connector._sync_bucket("b1")

        assert prefixes == [None]
        connector.data_entities_processor.on_record_deleted.assert_not_awaited()



class _AllRecorded:
    """Every listed object already has a record, so the date cutoff alone decides what is skipped."""

    def __contains__(self, _: object) -> bool:
        return True

_JAN = [datetime(2026, 1, day, tzinfo=timezone.utc) for day in (1, 2, 3)]


def _ms(moment):
    return int(moment.timestamp() * 1000)


def _extension_filter(extensions):
    from app.connectors.core.registry.filters import Filter, FilterType, ListOperator

    return FilterCollection(
        filters=[Filter(key="file_extensions", value=extensions, type=FilterType.LIST, operator=ListOperator.IN)]
    )


class TestFailedObjectCheckpoint:
    """An object that fails to process holds the checkpoint back, so the next sync retries it."""

    @staticmethod
    def _prepare(connector, objects, failing=(), raising=()):
        async def list_objects_v2(**kwargs):
            contents = [{"Key": key, **({"LastModified": at} if at else {})} for key, at in objects]
            return _resp(True, {"Contents": contents, "IsTruncated": False})

        async def process(obj, bucket_name):
            if obj["Key"] in raising:
                raise RuntimeError("boom")
            return (None, []) if obj["Key"] in failing else (MagicMock(), [])

        connector.sync_filters = FilterCollection()
        connector.data_source = MagicMock()
        connector.data_source.list_objects_v2 = list_objects_v2
        connector.record_sync_point = _in_memory_sync_points()
        connector._ensure_parent_folders_exist = AsyncMock()
        connector._process_s3_object = AsyncMock(side_effect=process)
        connector.data_entities_processor.on_new_records = AsyncMock()

    @staticmethod
    def _saved_time(connector):
        return connector.record_sync_point.saved.get("FILE/bucket/b1", {}).get("last_sync_time")

    @staticmethod
    async def _sync(connector):
        from app.connectors.core.registry.folder_scope import FolderScope

        await connector._sync_bucket_prefix("b1", "", FolderScope(), _AllRecorded(), [])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("key", "folders"), [("d//x.txt", ["d", "d/"]), ("d//", ["d"])],
                             ids=["needs-its-old-id", "needs-its-new-id"])
    async def test_a_queued_marker_move_is_saved_before_a_folder_needs_its_ids(
            self, connector, key, folders) -> None:
        # The legacy "d/" leaves "b1/d/" for "b1/d": "d//x.txt" needs a folder "b1/d/" of its own, and
        # "d//" the folder "b1/d" the move goes to, which must not stand there before the move does.
        from app.connectors.core.registry.folder_scope import FolderScope

        self._prepare(connector, [("d/", _JAN[0]), (key, _JAN[0])])
        legacy, file = MagicMock(id="legacy", external_record_id="b1/d"), MagicMock(id="x")
        events: list = []

        async def process(obj: dict, bucket_name: str) -> tuple:
            if obj["Key"] == "d/":
                connector._moved_record_ids.setdefault("b1", {})["legacy"] = "b1/d/"
                return legacy, []
            return file, []

        processor = connector.data_entities_processor
        processor.get_records_by_external_ids = AsyncMock(return_value={})
        processor.on_records_moved = AsyncMock(side_effect=lambda moves: events.append(("moved", moves)))
        connector._process_s3_object = AsyncMock(side_effect=process)
        connector._ensure_parent_folders_exist = AsyncMock(
            side_effect=lambda bucket, segments, key="": events.append(("folders", segments)))

        await connector._sync_bucket_prefix("b1", "", FolderScope(), {"b1/d/"}, [])

        assert events[:2] == [("moved", [("b1/d/", legacy, [])]), ("folders", folders)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing", ["flush", "processing"])
    async def test_only_a_failed_write_outside_an_objects_processing_leaves_the_bucket_unseen(
            self, connector, failing) -> None:
        # A batch saved early for "d//" may hold other objects' records: the full sync must not unlink them.
        from app.connectors.core.registry.folder_scope import FolderScope

        self._prepare(connector, [("d/", _JAN[0]), ("d//", _JAN[0])], raising={"d//"} if failing == "processing" else ())
        legacy = MagicMock(id="legacy", external_record_id="b1/d")
        process = connector._process_s3_object.side_effect

        async def queue_the_marker_move(obj: dict, bucket_name: str) -> tuple:
            if obj["Key"] == "d/":
                connector._moved_record_ids.setdefault("b1", {})["legacy"] = "b1/d/"
                return legacy, []
            return await process(obj, bucket_name)

        connector._process_s3_object = AsyncMock(side_effect=queue_the_marker_move)
        connector.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value={})
        connector.data_entities_processor.on_records_moved = AsyncMock(
            side_effect=[RuntimeError("db"), None] if failing == "flush" else None)
        connector._skipped_part_of_a_bucket = False

        await connector._sync_bucket_prefix("b1", "", FolderScope(), {"b1/d/"}, [])

        assert connector._skipped_part_of_a_bucket is (failing == "flush")

    @pytest.mark.asyncio
    async def test_objects_set_aside_are_saved_a_batch_at_a_time(self, connector) -> None:
        connector.batch_size = 2
        connector._ensure_parent_folders_exist = AsyncMock()
        connector._process_s3_object = AsyncMock(side_effect=lambda obj, _b: (MagicMock(id=obj["Key"]), []))
        connector._save_records = AsyncMock()
        parked = [({"Key": f"!d/{n}.txt"}, ["!d"], "", None) for n in range(5)]

        records = await connector._process_parked("bucket", parked, FailedItems(), set())

        assert connector._save_records.await_count == 2, "two full batches saved on the way"
        assert [r.id for r, _ in records] == ["!d/4.txt"], "the rest is left for the caller's save"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["no-record", "raises"])
    async def test_an_object_set_aside_that_fails_keeps_the_full_sync_from_unlinking(self, connector, failure) -> None:
        # Its stored record is kept by the listing; an unlink after a full sync would strip its links.
        connector._ensure_parent_folders_exist = AsyncMock()
        if failure == "raises":
            connector._process_s3_object = AsyncMock(side_effect=RuntimeError("lookup failed"))
        else:
            connector._process_s3_object = AsyncMock(return_value=(None, []))
        failed, listed = FailedItems(), set()

        records = await connector._process_parked(
            "bucket", [({"Key": "/d//"}, ["d"], "bucket/d//", None)], failed, listed)

        assert records == [] and failed.count == 1
        assert connector.full_sync_coverage().complete is False
        assert "bucket/d//" in listed and "bucket/d//" in connector._failed_legacy_ids

    @pytest.mark.asyncio
    @pytest.mark.parametrize("saved_position", [True, False], ids=["resumed", "from-the-start"])
    async def test_a_listing_resumed_from_a_saved_position_marks_its_bucket(self, connector, saved_position) -> None:
        # Its markers before the saved position are unseen; one listed from the start sees them all.
        from app.connectors.core.registry.folder_scope import FolderScope

        self._prepare(connector, [("a.txt", None)])
        if saved_position:
            connector.record_sync_point.saved["FILE/bucket/b1"] = {"continuation_token": "t", "listing_started_at": 1}
        seen: list[bool] = []

        async def process(obj: dict, bucket_name: str) -> tuple[MagicMock, list]:
            seen.append(bucket_name in connector._resumed_buckets)
            return MagicMock(), []

        connector._process_s3_object = AsyncMock(side_effect=process)

        await connector._sync_bucket_prefix("b1", "", FolderScope(), set(), [])

        assert seen == [saved_position]

    @pytest.mark.asyncio
    async def test_a_listing_leaves_other_buckets_marker_reservations_alone(self, connector) -> None:
        # Buckets are listed at the same time: one must not clear another's failed-marker reservation.
        from app.connectors.core.registry.folder_scope import FolderScope

        self._prepare(connector, [])
        connector._failed_legacy_ids = {"other/d/", "b1/old/"}
        connector._legacy_markers_found = {"other/e/", "b1/older/"}

        await connector._sync_bucket_prefix("b1", "", FolderScope(), set(), [])

        assert connector._failed_legacy_ids == {"other/d/"} and connector._legacy_markers_found == {"other/e/"}

    @pytest.mark.asyncio
    async def test_a_failed_object_holds_the_checkpoint_before_it(self, connector):
        self._prepare(connector, [("a.pdf", _JAN[0]), ("b.pdf", _JAN[1]), ("c.pdf", _JAN[2])], failing={"b.pdf"})

        await self._sync(connector)

        assert self._saved_time(connector) == _ms(_JAN[1]) - 1

    @pytest.mark.asyncio
    async def test_an_object_that_raises_holds_the_checkpoint_too(self, connector):
        self._prepare(connector, [("a.pdf", _JAN[0]), ("b.pdf", _JAN[1]), ("c.pdf", _JAN[2])], raising={"b.pdf"})

        await self._sync(connector)

        assert self._saved_time(connector) == _ms(_JAN[1]) - 1

    @pytest.mark.asyncio
    async def test_the_next_sync_retries_it_and_then_advances(self, connector):
        objects = [("a.pdf", _JAN[0]), ("b.pdf", _JAN[1]), ("c.pdf", _JAN[2])]
        self._prepare(connector, objects, failing={"b.pdf"})
        await self._sync(connector)
        saved = connector.record_sync_point

        self._prepare(connector, objects)
        connector.record_sync_point = saved
        await self._sync(connector)

        retried = [c.args[0]["Key"] for c in connector._process_s3_object.await_args_list]
        assert retried == ["b.pdf", "c.pdf"]
        assert self._saved_time(connector) == _ms(_JAN[2])

    @pytest.mark.asyncio
    async def test_a_filtered_out_object_does_not_hold_the_checkpoint(self, connector):
        self._prepare(connector, [("a.pdf", _JAN[0]), ("b.txt", _JAN[1]), ("c.pdf", _JAN[2])])
        connector.sync_filters = _extension_filter(["pdf"])

        await self._sync(connector)

        assert self._saved_time(connector) == _ms(_JAN[2])

    @pytest.mark.asyncio
    async def test_a_failure_with_no_time_does_not_hold_the_checkpoint(self, connector):
        # An object with no time passes the date cutoff every run, so it is retried anyway.
        self._prepare(connector, [("a.pdf", _JAN[0]), ("b.pdf", None)], failing={"b.pdf"})

        await self._sync(connector)

        assert self._saved_time(connector) == _ms(_JAN[0])

    @pytest.mark.asyncio
    async def test_an_old_failed_folder_does_not_rewind_the_checkpoint(self, connector):
        self._prepare(connector, [("dir/", _JAN[0])], failing={"dir/"})
        connector.record_sync_point.saved["FILE/bucket/b1"] = {"last_sync_time": _ms(_JAN[2])}

        await self._sync(connector)

        assert [c.args[0]["Key"] for c in connector._process_s3_object.await_args_list] == ["dir/"]
        assert self._saved_time(connector) == _ms(_JAN[2])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing", [{"b.pdf"}, set()])
    async def test_a_failed_final_save_clears_the_token_and_fails_the_sync(self, connector, failing):
        # The unsaved records sit on pages the resume token would skip.
        self._prepare(connector, [], failing=failing)
        connector.batch_size = 100
        pages = iter([
            _resp(True, {
                "Contents": [{"Key": "a.pdf", "LastModified": _JAN[0]}],
                "IsTruncated": True,
                "NextContinuationToken": "t1",
            }),
            _resp(True, {
                "Contents": [{"Key": k, "LastModified": at} for k, at in zip(("b.pdf", "c.pdf"), _JAN[1:])],
                "IsTruncated": False,
            }),
        ])

        async def listing(**kwargs):
            return next(pages)

        connector.data_source.list_objects_v2 = listing
        connector.data_entities_processor.on_new_records = AsyncMock(side_effect=[None, RuntimeError("db")])

        with pytest.raises(RuntimeError, match="db"):
            await self._sync(connector)

        tokens = [
            c.args[1]["continuation_token"]
            for c in connector.record_sync_point.update_sync_point.await_args_list
            if "continuation_token" in c.args[1]
        ]
        assert tokens == ["t1", None]
        saved = connector.record_sync_point.saved["FILE/bucket/b1"]
        assert saved["continuation_token"] is None
        assert "last_sync_time" not in saved

    @pytest.mark.asyncio
    async def test_a_failed_token_clear_does_not_hide_the_save_error(self, connector):
        self._prepare(connector, [("a.pdf", _JAN[0])])
        connector.batch_size = 100
        connector.data_entities_processor.on_new_records = AsyncMock(side_effect=RuntimeError("db"))
        connector.record_sync_point.update_sync_point = AsyncMock(side_effect=OSError("kv down"))

        with pytest.raises(RuntimeError, match="db"):
            await self._sync(connector)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", ["fails", "raises", "saved"])
    async def test_a_marker_keeps_the_record_stored_under_its_raw_key(self, connector, outcome) -> None:
        from app.connectors.core.registry.folder_scope import FolderScope

        self._prepare(connector, [("d/", _JAN[0])], failing={"d/"} if outcome == "fails" else (),
                      raising={"d/"} if outcome == "raises" else ())

        if outcome == "saved":
            process = connector._process_s3_object.side_effect

            async def found_its_legacy_record(obj: dict, bucket_name: str) -> tuple:
                connector._legacy_markers_found.add("b1/d/")
                return await process(obj, bucket_name)
            connector._process_s3_object = AsyncMock(side_effect=found_its_legacy_record)

        listed, _ = await connector._sync_bucket_prefix("b1", "", FolderScope(), {"b1/d/"}, [])

        # Saved, the record moves off the ID or, in the trash, stays there and must not be purged.
        assert "b1/d/" in listed
        # Not converted, the ID stays this marker's: a later folder of this run must not take it.
        assert ("b1/d/" in connector._failed_legacy_ids) is (outcome != "saved")

    @pytest.mark.asyncio
    async def test_a_marker_does_not_keep_the_folder_an_empty_segment_implied(self, connector) -> None:
        # "b1/d/" was the folder of "d//x.txt", deleted since; the marker "d/" is its folder "b1/d".
        from app.connectors.core.registry.folder_scope import FolderScope

        self._prepare(connector, [("d/", _JAN[0])])

        listed, _ = await connector._sync_bucket_prefix("b1", "", FolderScope(), {"b1/d", "b1/d/"}, [])

        assert "b1/d" in listed and "b1/d/" not in listed
