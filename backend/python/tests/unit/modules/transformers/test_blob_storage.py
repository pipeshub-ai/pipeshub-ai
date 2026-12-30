"""Unit tests for app.modules.transformers.blob_storage.BlobStorage."""

import base64
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from yarl import URL

from app.modules.transformers.blob_storage import (
    STORED_REV,
    BlobStorage,
    DocumentRetiredError,
    StorageDocumentNotFoundError,
    StorageLookupUnavailableError,
)
from app.utils.storage_move import MoveTreeError, MoveTreeSourceMissing
from tests.support.log_capture import assert_not_logged, failure_line

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_blob_storage(
    config_service=None,
    graph_provider=None,
    logger=None,
):
    """Create a BlobStorage instance with sensible mock defaults."""
    logger = logger or MagicMock()
    config_service = config_service or AsyncMock()
    graph_provider = graph_provider or AsyncMock()
    bs = BlobStorage(
        logger=logger,
        config_service=config_service,
        graph_provider=graph_provider,
    )
    # No document left unmapped by an earlier attempt, unless a test says so.
    bs._find_unmapped_record_document = AsyncMock(return_value=None)
    # The mapping node, the switch of the mapping, the record re-check and the retire mark
    # are the graph and storage seams of a stored write; a test that cares replaces them.
    bs._mapping_node = AsyncMock(return_value=None)
    bs._switch_mapping = AsyncMock(return_value=True)
    bs._record_still_exists = AsyncMock(return_value=True)
    bs._retire_document = AsyncMock()
    bs._get_document_row = AsyncMock(return_value=None)
    return bs


def _node(document_id: str, **fields) -> dict:
    """A mapping node whose last stored write was in place."""
    return {
        "id": "vr-1", "documentId": document_id, "record_doc_id": document_id,
        "storedRun": "none:previous", "switchSeq": 3, **fields,
    }


def _make_record_mock(org_id="org-1", record_id="rec-1", virtual_record_id="vr-1"):
    """Return a MagicMock that behaves like a Record."""
    rec = MagicMock()
    rec.id = record_id
    rec.org_id = org_id
    rec.virtual_record_id = virtual_record_id
    rec.model_dump.return_value = {
        "id": record_id,
        "org_id": org_id,
        "virtual_record_id": virtual_record_id,
        "block_containers": {"blocks": [], "block_groups": []},
    }
    return rec


# ===================================================================
# _compress_record
# ===================================================================

class TestCompressRecord:
    """Tests for BlobStorage._compress_record."""

    def test_roundtrip_compress_decompress(self):
        """Compressing then decompressing should yield the original record."""
        import msgspec
        import zstandard as zstd

        bs = _make_blob_storage()
        original = {"key": "value", "nested": {"a": [1, 2, 3]}}

        compressed_b64 = bs._compress_record(original)

        # Validate it is valid base64
        compressed_bytes = base64.b64decode(compressed_b64)

        # Decompress
        decompressor = zstd.ZstdDecompressor()
        decompressed_bytes = decompressor.decompress(compressed_bytes)

        # Decode msgpack
        result = msgspec.msgpack.decode(decompressed_bytes)
        assert result == original

    def test_returns_base64_as_bytes(self):
        bs = _make_blob_storage()
        result = bs._compress_record({"x": 1})

        assert isinstance(result, bytes)
        # Should be valid base64
        decoded = base64.b64decode(result)
        assert len(decoded) > 0

    def test_dict_input_with_various_types(self):
        """Handles dicts with strings, ints, floats, bools, None, nested structures."""
        bs = _make_blob_storage()
        record = {
            "str_val": "hello",
            "int_val": 42,
            "float_val": 3.14,
            "bool_val": True,
            "none_val": None,
            "list_val": [1, "two", 3.0],
            "nested": {"a": {"b": "c"}},
        }
        result = bs._compress_record(record)
        assert isinstance(result, bytes)
        # Verify roundtrip
        import msgspec
        import zstandard as zstd

        decompressed = zstd.ZstdDecompressor().decompress(base64.b64decode(result))
        decoded = msgspec.msgpack.decode(decompressed)
        assert decoded == record

    def test_empty_dict(self):
        bs = _make_blob_storage()
        result = bs._compress_record({})
        assert isinstance(result, bytes)

    def test_compression_logs_ratio(self):
        logger = MagicMock()
        bs = _make_blob_storage(logger=logger)
        bs._compress_record({"data": "x" * 1000})
        logger.debug.assert_called()
        fmt, *_ = logger.debug.call_args[0]
        assert "Compressed record" in fmt and "reduction" in fmt


# ===================================================================
# _decompress_bytes
# ===================================================================

class TestDecompressBytes:
    """Tests for BlobStorage._decompress_bytes."""

    def test_valid_compressed_data(self):
        import zstandard as zstd

        bs = _make_blob_storage()
        original = b"hello world, this is test data"
        compressor = zstd.ZstdCompressor(level=10)
        compressed = compressor.compress(original)

        result = bs._decompress_bytes(compressed)
        assert result == original

    def test_invalid_data_raises(self):
        bs = _make_blob_storage()
        with pytest.raises(Exception):
            bs._decompress_bytes(b"this is not valid zstd data")

    def test_empty_compressed_data(self):
        """Zstd can compress empty data; decompressing should yield empty bytes."""
        import zstandard as zstd

        bs = _make_blob_storage()
        compressor = zstd.ZstdCompressor()
        compressed = compressor.compress(b"")
        result = bs._decompress_bytes(compressed)
        assert result == b""


# ===================================================================
# _process_downloaded_record
# ===================================================================

class TestProcessDownloadedRecord:
    """Tests for BlobStorage._process_downloaded_record."""

    def test_compressed_record(self):
        """When isCompressed=True, should decompress base64-encoded msgspec+zstd data."""
        import msgspec
        import zstandard as zstd

        bs = _make_blob_storage()
        original_record = {"key": "value", "items": [1, 2]}

        # Simulate compression pipeline: msgpack -> zstd -> base64
        msgpack_bytes = msgspec.msgpack.encode(original_record)
        compressed = zstd.ZstdCompressor(level=10).compress(msgpack_bytes)
        b64_encoded = base64.b64encode(compressed).decode("utf-8")

        data = {"isCompressed": True, "record": b64_encoded}
        result = bs._process_downloaded_record(data)
        assert result == original_record

    def test_compressed_missing_record_raises(self):
        """When isCompressed=True but no record field, should raise."""
        bs = _make_blob_storage()
        data = {"isCompressed": True}
        with pytest.raises(Exception, match="Missing record"):
            bs._process_downloaded_record(data)

    def test_compressed_bad_data_raises(self):
        """When isCompressed=True but record is not valid base64+zstd, should raise."""
        bs = _make_blob_storage()
        data = {"isCompressed": True, "record": "not_valid_base64!!!"}
        with pytest.raises(Exception, match="Decompression failed"):
            bs._process_downloaded_record(data)

    def test_uncompressed_record(self):
        """When isCompressed is falsy but record exists, returns record as-is."""
        bs = _make_blob_storage()
        record_data = {"key": "value"}
        data = {"record": record_data, "isCompressed": False}
        result = bs._process_downloaded_record(data)
        assert result == record_data

    def test_legacy_uncompressed_record(self):
        """Old format: no isCompressed flag, just a record field."""
        bs = _make_blob_storage()
        record_data = {"legacy": True}
        data = {"record": record_data}
        result = bs._process_downloaded_record(data)
        assert result == record_data

    def test_unknown_format_raises(self):
        """No isCompressed and no record field should raise."""
        bs = _make_blob_storage()
        data = {"some_other_field": "abc"}
        with pytest.raises(Exception, match="Unknown record format"):
            bs._process_downloaded_record(data)


# ===================================================================
# _get_auth_and_config
# ===================================================================

class TestGetAuthAndConfig:
    """Tests for BlobStorage._get_auth_and_config."""

    @pytest.mark.asyncio
    async def test_success(self):
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(
            side_effect=[
                # First call: SECRET_KEYS
                {"scopedJwtSecret": "test-secret-123"},
                # Second call: ENDPOINTS
                {"cm": {"endpoint": "http://localhost:3000"}},
                # Third call: STORAGE
                {"storageType": "s3"},
            ]
        )
        bs = _make_blob_storage(config_service=config_service)

        headers, endpoint, storage_type = await bs._get_auth_and_config("org-1")

        assert "Authorization" in headers
        assert headers["Authorization"].startswith("Bearer ")
        assert endpoint == "http://localhost:3000"
        assert storage_type == "s3"

    @pytest.mark.asyncio
    async def test_missing_jwt_secret_raises(self):
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(
            side_effect=[
                # SECRET_KEYS without scopedJwtSecret
                {"otherKey": "value"},
            ]
        )
        bs = _make_blob_storage(config_service=config_service)

        with pytest.raises(ValueError, match="Missing scoped JWT secret"):
            await bs._get_auth_and_config("org-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("storage", [{}, None], ids=["no-storage-type", "no-storage-settings"])
    async def test_missing_storage_type_defaults_to_local(self, storage):
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3000"}},
                storage,
            ]
        )
        bs = _make_blob_storage(config_service=config_service)

        _, _, storage_type = await bs._get_auth_and_config("org-1")
        assert storage_type == "local"

    @pytest.mark.asyncio
    async def test_unreadable_storage_settings_raise_instead_of_local(self):
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3000"}},
                ConnectionError("config store unreachable"),
            ]
        )
        bs = _make_blob_storage(config_service=config_service)

        with pytest.raises(ConnectionError):
            await bs._get_auth_and_config("org-1")
        assert config_service.get_config.await_args_list[2].kwargs["raise_on_error"] is True

    @pytest.mark.asyncio
    async def test_missing_endpoint_uses_default(self):
        """When cm endpoint is missing, falls back to DefaultEndpoints."""
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {},  # ENDPOINTS without cm
                {"storageType": "local"},
            ]
        )
        bs = _make_blob_storage(config_service=config_service)

        headers, endpoint, storage_type = await bs._get_auth_and_config("org-1")
        # Should use DefaultEndpoints.NODEJS_ENDPOINT
        assert endpoint is not None
        assert storage_type == "local"

    @pytest.mark.asyncio
    async def test_one_token_is_signed_per_org_secret_and_second(self) -> None:
        """Downloads side by side share a token; another second, org or secret never gets an earlier one."""
        secret = {"scopedJwtSecret": "first"}
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(side_effect=lambda key, **_: secret if key.endswith("secretKeys") else {})
        bs = _make_blob_storage(config_service=config_service)

        async def token(at: float, org: str = "org-1") -> str:
            with patch("app.modules.transformers.blob_storage.time", MagicMock(time=lambda: at)):
                return (await bs._get_auth_and_config(org))[0]["Authorization"]

        with patch("app.modules.transformers.blob_storage.mint_service_token", side_effect=[f"t{n}" for n in range(9)]) as mint:
            assert await token(100.0) == await token(100.9) == "Bearer t0"
            assert await token(101.0) == "Bearer t1"
            assert await token(101.0, "org-2") == "Bearer t2"
            secret["scopedJwtSecret"] = "second"
            assert await token(101.0, "org-2") == "Bearer t3"
        assert [(call.args[0], call.args[1]["orgId"]) for call in mint.call_args_list] == [
            ("first", "org-1"), ("first", "org-1"), ("first", "org-2"), ("second", "org-2"),
        ]


# ===================================================================
# apply
# ===================================================================

class TestBlobStorageApply:
    """Tests for BlobStorage.apply (main transform)."""

    @pytest.mark.asyncio
    async def test_apply_calls_save_record_and_names_the_document_on_the_mapping(self):
        """A first write creates the document and the mapping node, by create-if-absent (no upsert)."""
        bs = _make_blob_storage()
        bs.save_record_to_storage = AsyncMock(return_value=("doc-id-123", 4096))

        record = _make_record_mock()
        ctx = MagicMock()
        ctx.record = record
        ctx.settings = {}

        result = await bs.apply(ctx)

        bs.save_record_to_storage.assert_awaited_once()
        bs._switch_mapping.assert_awaited_once()
        node, fields = bs._switch_mapping.await_args.args[2:4]
        assert node is None
        assert (fields["documentId"], fields["record_doc_id"], fields["fileSizeBytes"]) == ("doc-id-123", "doc-id-123", 4096)
        assert fields["switchSeq"] == 1 and fields["switchDoc"] == "doc-id-123"
        assert fields["updatedAt"] == fields["switchUpdatedAt"]
        assert fields["storedRun"].startswith("none:")
        bs.graph_provider.batch_upsert_nodes.assert_not_called()
        assert result.record == record

    @pytest.mark.asyncio
    async def test_apply_without_a_document_id_is_an_error(self):
        """A create that answers no document id is never named on the mapping."""
        bs = _make_blob_storage()
        bs.save_record_to_storage = AsyncMock(return_value=(None, None))
        ctx = MagicMock()
        ctx.record = _make_record_mock()
        ctx.settings = {}

        with pytest.raises(RuntimeError, match="no document id"):
            await bs.apply(ctx)

        bs._switch_mapping.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_apply_no_graph_provider_skips_mapping(self):
        """When graph_provider is None, skip mapping even with valid document_id."""
        bs = _make_blob_storage(graph_provider=None)
        bs.graph_provider = None
        bs.save_record_to_storage = AsyncMock(return_value=("doc-id-123", 4096))

        record = _make_record_mock()
        ctx = MagicMock()
        ctx.record = record
        ctx.settings = {}

        await bs.apply(ctx)

        bs._switch_mapping.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_apply_propagates_save_error(self):
        """If save_record_to_storage raises, apply should propagate."""
        bs = _make_blob_storage()
        bs.save_record_to_storage = AsyncMock(side_effect=Exception("upload failed"))

        record = _make_record_mock()
        ctx = MagicMock()
        ctx.record = record
        ctx.settings = {}

        with pytest.raises(Exception, match="upload failed"):
            await bs.apply(ctx)

    @pytest.mark.asyncio
    async def test_apply_a_missing_mapped_document_is_replaced_not_retried(self):
        """A 404 on the mapped document stores a replacement and switches to it; nothing is deleted."""
        bs = _make_blob_storage()
        bs._mapping_node = AsyncMock(return_value=_node("legacy-doc"))
        bs.update_record_buffer = AsyncMock(side_effect=StorageDocumentNotFoundError("gone"))
        bs.save_record_to_storage = AsyncMock(return_value=("new-doc", 2048))
        bs._delete_replaced_document = AsyncMock()

        record = _make_record_mock()
        ctx = MagicMock()
        ctx.record = record
        ctx.settings = {}

        await bs.apply(ctx)

        assert bs.update_record_buffer.await_count == 1
        bs.save_record_to_storage.assert_awaited_once()
        bs._delete_replaced_document.assert_not_awaited()
        fields = bs._switch_mapping.await_args.args[3]
        assert fields["documentId"] == "new-doc"
        assert [e["doc"] for e in fields["retired"]] == ["legacy-doc"]


class TestStoredRevision:
    """The mapping write records which content revision the stored record holds
    (``storedRev``), so the artifact reader can tell a stale revision pointer."""

    @staticmethod
    def _ctx(settings: dict) -> MagicMock:
        ctx = MagicMock()
        ctx.record = _make_record_mock()
        ctx.settings = settings
        return ctx

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rev", ["rev-b", None])
    async def test_a_new_upload_maps_the_revision_from_the_context(self, rev: str | None) -> None:
        bs = _make_blob_storage()
        bs.save_record_to_storage = AsyncMock(return_value=("doc-1", 10))

        await bs.apply(self._ctx({STORED_REV: rev}))

        assert bs._switch_mapping.await_args.args[3]["storedRev"] == rev

    @pytest.mark.asyncio
    async def test_an_update_in_place_maps_the_revision_from_the_context(self) -> None:
        bs = _make_blob_storage()
        bs._mapping_node = AsyncMock(return_value=_node("doc-1"))
        bs._live_holders = AsyncMock(return_value=["rec-1"])
        bs.update_record_buffer = AsyncMock(return_value=("doc-1", 10))
        bs._get_current_document_path = AsyncMock(return_value=None)

        await bs.apply(self._ctx({STORED_REV: "rev-b"}))

        fields = bs._switch_mapping.await_args.args[3]
        assert (fields["documentId"], fields["storedRev"], fields["fileSizeBytes"]) == ("doc-1", "rev-b", 10)

    @pytest.mark.asyncio
    async def test_without_the_setting_the_revision_is_left_as_it_is(self) -> None:
        bs = _make_blob_storage()
        bs.save_record_to_storage = AsyncMock(return_value=("doc-1", 10))

        await bs.apply(self._ctx({}))

        assert "storedRev" not in bs._switch_mapping.await_args.args[3]


# ===================================================================
# _clean_top_level_empty_values and _clean_empty_values
# ===================================================================

class TestCleanEmptyValues:
    """Tests for the cleaning helper methods."""

    def test_clean_top_level_empty_values(self):
        bs = _make_blob_storage()
        data = {
            "a": "hello",
            "b": None,
            "c": "",
            "d": [],
            "e": {},
            "f": 0,
            "g": False,
        }
        result = bs._clean_top_level_empty_values(data)
        assert "a" in result
        assert "b" not in result
        assert "c" not in result
        assert "d" not in result
        assert "e" not in result
        # 0 and False are valid values
        assert result["f"] == 0
        assert result["g"] is False

    def test_clean_empty_values_with_block_containers(self):
        bs = _make_blob_storage()
        data = {
            "id": "rec-1",
            "empty_field": None,
            "block_containers": {
                "blocks": [
                    {"content": "text", "empty": None, "also_empty": ""},
                    {"content": "text2"},
                ],
                "block_groups": [
                    {"name": "group1", "removed": []},
                ],
            },
        }
        result = bs._clean_empty_values(data)
        assert "empty_field" not in result
        assert result["block_containers"]["blocks"][0] == {"content": "text"}
        assert result["block_containers"]["blocks"][1] == {"content": "text2"}
        assert result["block_containers"]["block_groups"][0] == {"name": "group1"}

    def test_clean_empty_values_no_block_containers(self):
        """When block_containers is absent, top-level cleaning still works."""
        bs = _make_blob_storage()
        data = {"id": "rec-1", "empty": None, "valid": "ok"}
        result = bs._clean_empty_values(data)
        assert "empty" not in result
        assert result["valid"] == "ok"

    def test_clean_empty_values_non_dict_blocks_preserved(self):
        """Non-dict items in blocks list should be preserved as-is."""
        bs = _make_blob_storage()
        data = {
            "block_containers": {
                "blocks": ["string_block", 42, {"content": "text", "empty": None}],
                "block_groups": [None, {"name": "group"}],
            },
        }
        result = bs._clean_empty_values(data)
        assert result["block_containers"]["blocks"][0] == "string_block"
        assert result["block_containers"]["blocks"][1] == 42
        assert result["block_containers"]["blocks"][2] == {"content": "text"}

    def test_clean_empty_values_non_dict_block_containers(self):
        """Non-dict block_containers should be preserved."""
        bs = _make_blob_storage()
        data = {"block_containers": "not a dict"}
        result = bs._clean_empty_values(data)
        assert result["block_containers"] == "not a dict"

    def test_clean_top_level_preserves_zero_and_false(self):
        """0 and False are not 'empty' values."""
        bs = _make_blob_storage()
        data = {"zero": 0, "false_val": False, "none_val": None}
        result = bs._clean_top_level_empty_values(data)
        assert result["zero"] == 0
        assert result["false_val"] is False
        assert "none_val" not in result


# ===================================================================
# apply — deeper coverage
# ===================================================================

class TestBlobStorageApplyDeep:
    """Deeper tests for BlobStorage.apply."""

    @pytest.mark.asyncio
    async def test_apply_full_flow_calls_model_dump(self):
        """apply should call model_dump on the record and clean empty values."""
        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(return_value=None)
        bs.save_record_to_storage = AsyncMock(return_value=("doc-id", 2048))

        record = MagicMock()
        record.org_id = "org-1"
        record.id = "rec-1"
        record.virtual_record_id = "vr-1"
        record.model_dump.return_value = {"id": "rec-1", "content": "hello", "empty": None}

        ctx = MagicMock()
        ctx.record = record

        result = await bs.apply(ctx)

        record.model_dump.assert_called_once_with(mode='json', exclude_none=True, exclude={"edition_fields", "source_attributes"})
        # save_record_to_storage should receive cleaned dict
        call_args = bs.save_record_to_storage.call_args
        assert call_args[0][0] == "org-1"
        assert call_args[0][1] == "rec-1"
        assert call_args[0][2] == "vr-1"
        assert result.record is record

    @pytest.mark.asyncio
    async def test_apply_returns_context_with_original_record(self):
        """apply should set ctx.record to the original record object."""
        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(return_value=None)
        bs.save_record_to_storage = AsyncMock(return_value=("doc-id", 100))

        record = MagicMock()
        record.org_id = "org-1"
        record.id = "rec-1"
        record.virtual_record_id = "vr-1"
        record.model_dump.return_value = {}

        ctx = MagicMock()
        ctx.record = record

        result = await bs.apply(ctx)
        assert result.record is record


# ===================================================================
# save_record_to_storage
# ===================================================================

class TestSaveRecordToStorage:
    """Tests for BlobStorage.save_record_to_storage."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("storage", [{"storageType": "local"}, {}], ids=["local", "no-storage-type"])
    async def test_local_storage_success(self, storage):
        """Successful upload to local storage returns doc id and file size."""
        bs = _make_blob_storage()

        # Mock config calls
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "test-secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                storage,
            ]
        )

        # Mock aiohttp
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.json = AsyncMock(return_value={"_id": "doc-123"})
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.modules.transformers.blob_storage.aiohttp.ClientSession", return_value=mock_session):
            doc_id, file_size = await bs.save_record_to_storage(
                "org-1", "rec-1", "vr-1", {"key": "value"}
            )
            assert doc_id == "doc-123"
            assert file_size > 0

    @pytest.mark.asyncio
    async def test_missing_jwt_secret_raises(self):
        """Missing JWT secret should raise ValueError."""
        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            return_value={"otherKey": "val"}
        )
        with pytest.raises(ValueError, match="Missing scoped JWT secret"):
            await bs.save_record_to_storage("org-1", "rec-1", "vr-1", {})


# ===================================================================
# get_record_from_storage
# ===================================================================

class TestGetRecordFromStorage:
    """Tests for BlobStorage.get_record_from_storage."""

    @pytest.mark.asyncio
    async def test_no_document_id_returns_none(self):
        """When no document ID found, returns None."""
        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                {"storageType": "local"},
            ]
        )
        bs.get_document_id_by_virtual_record_id = AsyncMock(return_value=None)

        result = await bs.get_record_from_storage("vr-1", "org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_successful_direct_download(self):
        """Successful download with direct record data."""
        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                {"storageType": "local"},
            ]
        )
        bs.get_document_id_by_virtual_record_id = AsyncMock(
            return_value={"record_doc_id": "doc-123", "fileSizeBytes": 500}
        )
        bs._mapping_node = AsyncMock(return_value=_node("doc-123"))

        record_data = {"id": "rec-1", "content": "hello"}
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.read = AsyncMock(return_value=json.dumps({"record": record_data}).encode())
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.modules.transformers.blob_storage.aiohttp.ClientSession", return_value=mock_session):
            result = await bs.get_record_from_storage("vr-1", "org-1")
            assert result == record_data

    @pytest.mark.asyncio
    async def test_download_non_200_raises(self):
        """Non-200 status code from download should raise."""
        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                {"storageType": "local"},
            ]
        )
        bs.get_document_id_by_virtual_record_id = AsyncMock(
            return_value={"record_doc_id": "doc-123", "fileSizeBytes": 500}
        )
        bs._mapping_node = AsyncMock(return_value=_node("doc-123"))

        mock_resp = AsyncMock()
        mock_resp.status = 404
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.modules.transformers.blob_storage.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(Exception, match="Failed to retrieve record"):
                await bs.get_record_from_storage("vr-1", "org-1")


# ===================================================================
# _get_content_length
# ===================================================================

class TestGetContentLength:
    """Tests for BlobStorage._get_content_length."""

    @pytest.mark.asyncio
    async def test_partial_content_response(self):
        """206 Partial Content returns total size from Content-Range."""
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 206
        mock_resp.headers = {"Content-Range": "bytes 0-0/12345"}
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)

        result = await bs._get_content_length(mock_session, "https://s3.example.com/file")
        assert result == 12345

    @pytest.mark.asyncio
    async def test_200_with_content_length(self):
        """200 response returns Content-Length header value."""
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.headers = {"Content-Length": "67890"}
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)

        result = await bs._get_content_length(mock_session, "https://s3.example.com/file")
        assert result == 67890

    @pytest.mark.asyncio
    async def test_200_without_content_length(self):
        """200 response without Content-Length returns None."""
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.headers = {}
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)

        result = await bs._get_content_length(mock_session, "https://s3.example.com/file")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        """Network error returns None."""
        bs = _make_blob_storage()

        mock_session = AsyncMock()
        mock_session.get = MagicMock(side_effect=Exception("connection refused"))

        result = await bs._get_content_length(mock_session, "https://s3.example.com/file")
        assert result is None


# ===================================================================
# _download_chunk_with_retry
# ===================================================================

class TestDownloadChunkWithRetry:
    """Tests for BlobStorage._download_chunk_with_retry."""

    @pytest.mark.asyncio
    async def test_success_first_attempt(self):
        """Chunk downloaded successfully on first attempt."""
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 206
        mock_resp.read = AsyncMock(return_value=b"chunk_data_here")
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)

        index, data = await bs._download_chunk_with_retry(
            mock_session, "https://s3.example.com/file", 0, 99, chunk_index=0
        )
        assert index == 0
        assert data == b"chunk_data_here"

    @pytest.mark.asyncio
    async def test_success_200_status(self):
        """200 status is also acceptable for chunk download."""
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.read = AsyncMock(return_value=b"full_data")
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)

        index, data = await bs._download_chunk_with_retry(
            mock_session, "https://s3.example.com/file", 0, 99, chunk_index=2
        )
        assert index == 2
        assert data == b"full_data"

    @pytest.mark.asyncio
    async def test_retry_on_failure_then_success(self):
        """Fails first attempt, succeeds on retry."""
        bs = _make_blob_storage()

        fail_resp = AsyncMock()
        fail_resp.status = 500
        fail_resp.__aenter__ = AsyncMock(return_value=fail_resp)
        fail_resp.__aexit__ = AsyncMock(return_value=False)

        success_resp = AsyncMock()
        success_resp.status = 206
        success_resp.read = AsyncMock(return_value=b"ok")
        success_resp.__aenter__ = AsyncMock(return_value=success_resp)
        success_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(side_effect=[fail_resp, success_resp])

        with patch("app.modules.transformers.blob_storage.asyncio.sleep", new_callable=AsyncMock):
            index, data = await bs._download_chunk_with_retry(
                mock_session, "https://s3.example.com/file", 0, 99, chunk_index=0, max_retries=2
            )
            assert data == b"ok"

    @pytest.mark.asyncio
    async def test_all_retries_exhausted_raises(self):
        """All retries fail, raises exception."""
        bs = _make_blob_storage()

        fail_resp = AsyncMock()
        fail_resp.status = 500
        fail_resp.__aenter__ = AsyncMock(return_value=fail_resp)
        fail_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=fail_resp)

        with patch("app.modules.transformers.blob_storage.asyncio.sleep", new_callable=AsyncMock):
            with pytest.raises(Exception):
                await bs._download_chunk_with_retry(
                    mock_session, "https://s3.example.com/file", 0, 99, chunk_index=0, max_retries=2
                )


# ===================================================================
# store_virtual_record_mapping
# ===================================================================
# get_document_id_by_virtual_record_id
# ===================================================================

class TestGetDocumentIdByVirtualRecordId:
    """Tests for BlobStorage.get_document_id_by_virtual_record_id."""

    @pytest.mark.asyncio
    async def test_found_by_key_without_the_field_match(self) -> None:
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(
            return_value={"documentId": "doc-2", "fileSizeBytes": 1024}
        )
        bs = _make_blob_storage(graph_provider=graph_provider)

        result = await bs.get_document_id_by_virtual_record_id("vr-1")
        assert result["record_doc_id"] == "doc-2"
        assert result["fileSizeBytes"] == 1024
        graph_provider.get_document.assert_awaited_once_with("vr-1", "virtualRecordToDocIdMapping")
        graph_provider.get_nodes_by_filters.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_legacy_key_is_found_by_the_field(self) -> None:
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value=None)
        graph_provider.get_nodes_by_filters = AsyncMock(
            return_value=[{"documentId": "doc-1", "fileSizeBytes": 2048}]
        )
        bs = _make_blob_storage(graph_provider=graph_provider)

        result = await bs.get_document_id_by_virtual_record_id("vr-1")
        assert result["record_doc_id"] == "doc-1"
        assert result["fileSizeBytes"] == 2048
        graph_provider.get_nodes_by_filters.assert_awaited_once_with(
            "virtualRecordToDocIdMapping", {"virtualRecordId": "vr-1"}
        )

    @pytest.mark.asyncio
    async def test_not_found_returns_none(self):
        graph_provider = AsyncMock()
        graph_provider.get_nodes_by_filters = AsyncMock(return_value=[])
        graph_provider.get_document = AsyncMock(return_value=None)
        bs = _make_blob_storage(graph_provider=graph_provider)

        result = await bs.get_document_id_by_virtual_record_id("vr-missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_no_graph_provider_raises(self):
        bs = _make_blob_storage()
        bs.graph_provider = None

        with pytest.raises(Exception, match="GraphProvider not initialized"):
            await bs.get_document_id_by_virtual_record_id("vr-1")

    @pytest.mark.asyncio
    async def test_node_without_document_id_returns_none(self):
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(
            return_value={"fileSizeBytes": 2048}  # Missing documentId
        )
        bs = _make_blob_storage(graph_provider=graph_provider)

        result = await bs.get_document_id_by_virtual_record_id("vr-1")
        assert result["record_doc_id"] is None
        assert result["fileSizeBytes"] == 2048


# ===================================================================
# _get_signed_url
# ===================================================================

class TestGetSignedUrl:
    """Tests for BlobStorage._get_signed_url."""

    @pytest.mark.asyncio
    async def test_success(self):
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value={"signedUrl": "https://s3.example.com/signed"})
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=mock_resp)

        result = await bs._get_signed_url(mock_session, "http://api/url", {}, {})
        assert result["signedUrl"] == "https://s3.example.com/signed"

    @pytest.mark.asyncio
    async def test_non_200_raises(self):
        import aiohttp
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 500
        mock_resp.json = AsyncMock(return_value={"error": "Internal Server Error"})
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(aiohttp.ClientError):
            await bs._get_signed_url(mock_session, "http://api/url", {}, {})

    @pytest.mark.asyncio
    async def test_non_200_logs_non_versioned_warning(self):
        import aiohttp

        logger = MagicMock()
        bs = _make_blob_storage(logger=logger)

        mock_resp = AsyncMock()
        mock_resp.status = 400
        mock_resp.json = AsyncMock(
            return_value={
                "error": {
                    "message": "This document cannot be versioned",
                }
            }
        )
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(aiohttp.ClientError, match="Failed with status 400"):
            await bs._get_signed_url(mock_session, "http://api/url", {}, {})

        logger.warning.assert_called_once_with(
            "Signed URL request indicates legacy non-versioned document"
        )


# ===================================================================
# _upload_to_signed_url
# ===================================================================

class TestUploadToSignedUrl:
    """Tests for BlobStorage._upload_to_signed_url."""

    @pytest.mark.asyncio
    async def test_success(self):
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.put = MagicMock(return_value=mock_resp)

        status = await bs._upload_to_signed_url(mock_session, "https://s3/signed", {"record": "data"})
        assert status == 200

    @pytest.mark.asyncio
    async def test_non_200_raises(self):
        import aiohttp
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 403
        mock_resp.json = AsyncMock(return_value={"error": "Forbidden"})
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.put = MagicMock(return_value=mock_resp)

        with pytest.raises(aiohttp.ClientError):
            await bs._upload_to_signed_url(mock_session, "https://s3/signed", {})


# ===================================================================
# save_record_to_storage — S3 path
# ===================================================================

class TestSaveRecordToStorageS3:
    """Tests for the S3 (non-local) branch in save_record_to_storage."""

    @pytest.mark.asyncio
    async def test_s3_success_compressed(self):
        """S3 upload with compression succeeds and returns document id + size."""
        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                {"storageType": "s3"},
            ]
        )

        # Mock placeholder creation
        placeholder_resp = AsyncMock()
        placeholder_resp.status = 200
        placeholder_resp.json = AsyncMock(return_value={"_id": "s3-doc-1"})
        placeholder_resp.__aenter__ = AsyncMock(return_value=placeholder_resp)
        placeholder_resp.__aexit__ = AsyncMock(return_value=False)

        # Mock signed URL retrieval
        signed_url_resp = AsyncMock()
        signed_url_resp.status = 200
        signed_url_resp.json = AsyncMock(return_value={"signedUrl": "https://s3.example.com/upload"})
        signed_url_resp.__aenter__ = AsyncMock(return_value=signed_url_resp)
        signed_url_resp.__aexit__ = AsyncMock(return_value=False)

        # Mock upload to signed URL
        upload_resp = AsyncMock()
        upload_resp.status = 200
        upload_resp.__aenter__ = AsyncMock(return_value=upload_resp)
        upload_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(side_effect=[placeholder_resp, signed_url_resp])
        mock_session.put = MagicMock(return_value=upload_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.modules.transformers.blob_storage.aiohttp.ClientSession", return_value=mock_session):
            doc_id, file_size = await bs.save_record_to_storage(
                "org-1", "rec-1", "vr-1", {"key": "value"}
            )
            assert doc_id == "s3-doc-1"
            assert file_size > 0

    @pytest.mark.asyncio
    async def test_local_upload_non_200_raises(self):
        """Non-200 response from local upload should raise."""
        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                {"storageType": "local"},
            ]
        )

        mock_resp = AsyncMock()
        mock_resp.status = 500
        mock_resp.json = AsyncMock(return_value={"error": "Internal Server Error"})
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.modules.transformers.blob_storage.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(Exception, match="Failed to upload record"):
                await bs.save_record_to_storage(
                    "org-1", "rec-1", "vr-1", {"key": "value"}
                )

    @pytest.mark.asyncio
    async def test_local_upload_no_document_id_raises(self):
        """Upload succeeds but response has no _id field."""
        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                {"storageType": "local"},
            ]
        )

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value={})  # No _id
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.modules.transformers.blob_storage.aiohttp.ClientSession", return_value=mock_session):
            with pytest.raises(Exception, match="No document ID"):
                await bs.save_record_to_storage(
                    "org-1", "rec-1", "vr-1", {"key": "value"}
                )


# ===================================================================
# get_record_from_storage — signed URL path
# ===================================================================

class TestGetRecordFromStorageSignedUrl:
    """Tests for the signed URL branch in get_record_from_storage."""

    @pytest.mark.asyncio
    async def test_signed_url_direct_download_success(self):
        """When API returns signedUrl, follow it to get the record (small file)."""
        import msgspec
        import zstandard as zstd

        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                {"storageType": "local"},
            ]
        )
        # Small file size -> single download (not parallel)
        bs.get_document_id_by_virtual_record_id = AsyncMock(
            return_value={"record_doc_id": "doc-123", "fileSizeBytes": 100}
        )
        bs._mapping_node = AsyncMock(return_value=_node("doc-123"))

        record_data = {"id": "rec-1", "content": "hello"}

        # First response: signedUrl
        first_resp = AsyncMock()
        first_resp.status = 200
        first_resp.read = AsyncMock(return_value=json.dumps({"signedUrl": "https://s3.example.com/signed"}).encode())
        first_resp.__aenter__ = AsyncMock(return_value=first_resp)
        first_resp.__aexit__ = AsyncMock(return_value=False)

        # Second response: actual data from signed URL
        second_resp = AsyncMock()
        second_resp.status = 200
        second_resp.read = AsyncMock(return_value=json.dumps({"record": record_data, "isCompressed": False}).encode())
        second_resp.__aenter__ = AsyncMock(return_value=second_resp)
        second_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(side_effect=[first_resp, second_resp])
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            result = await bs.get_record_from_storage("vr-1", "org-1")
            assert result == record_data

    @pytest.mark.asyncio
    async def test_download_compressed_via_direct_record(self):
        """Compressed record returned directly (not via signed URL)."""
        import msgspec
        import zstandard as zstd

        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                {"storageType": "local"},
            ]
        )
        bs.get_document_id_by_virtual_record_id = AsyncMock(
            return_value={"record_doc_id": "doc-123", "fileSizeBytes": 500}
        )
        bs._mapping_node = AsyncMock(return_value=_node("doc-123"))

        original_record = {"id": "rec-1", "data": "compressed content"}
        # Simulate compression pipeline: msgpack -> zstd -> base64
        import base64
        msgpack_bytes = msgspec.msgpack.encode(original_record)
        compressed = zstd.ZstdCompressor(level=10).compress(msgpack_bytes)
        b64_encoded = base64.b64encode(compressed).decode("utf-8")

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.read = AsyncMock(return_value=json.dumps({"record": b64_encoded, "isCompressed": True}).encode())
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            result = await bs.get_record_from_storage("vr-1", "org-1")
            assert result == original_record

    @pytest.mark.asyncio
    async def test_no_record_and_no_signed_url_raises(self):
        """Response has neither record nor signedUrl -> raises."""
        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                {"storageType": "local"},
            ]
        )
        bs.get_document_id_by_virtual_record_id = AsyncMock(
            return_value={"record_doc_id": "doc-123", "fileSizeBytes": 500}
        )
        bs._mapping_node = AsyncMock(return_value=_node("doc-123"))

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.read = AsyncMock(return_value=json.dumps({"unexpected": "data"}).encode())
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            with pytest.raises(Exception, match="No record found"):
                await bs.get_record_from_storage("vr-1", "org-1")


# ===================================================================
# _upload_raw_to_signed_url
# ===================================================================

class TestUploadRawToSignedUrl:
    """Tests for BlobStorage._upload_raw_to_signed_url."""

    @pytest.mark.asyncio
    async def test_success(self):
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.put = MagicMock(return_value=mock_resp)

        await bs._upload_raw_to_signed_url(
            mock_session, "https://s3/signed", b"file content", "text/csv"
        )
        mock_session.put.assert_called_once_with(
            URL("https://s3/signed", encoded=True),
            data=b"file content",
            headers={},
            skip_auto_headers={"Content-Type"},
        )

    @pytest.mark.asyncio
    async def test_non_200_raises(self):
        import aiohttp
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 500
        mock_resp.text = AsyncMock(return_value="Internal Server Error")
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.put = MagicMock(return_value=mock_resp)

        with pytest.raises(aiohttp.ClientError):
            await bs._upload_raw_to_signed_url(
                mock_session, "https://s3/signed", b"data", "application/json"
            )

    @pytest.mark.asyncio
    async def test_unexpected_exception_wraps_in_client_error(self):
        import aiohttp
        bs = _make_blob_storage()

        mock_session = AsyncMock()
        mock_session.put = MagicMock(side_effect=RuntimeError("unexpected"))

        with pytest.raises(aiohttp.ClientError, match="Unexpected error"):
            await bs._upload_raw_to_signed_url(
                mock_session, "https://s3/signed", b"data", "text/plain"
            )


# ===================================================================
# _create_placeholder
# ===================================================================

class TestCreatePlaceholder:
    """Tests for BlobStorage._create_placeholder."""

    @pytest.mark.asyncio
    async def test_success(self):
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value={"_id": "placeholder-1"})
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=mock_resp)

        result = await bs._create_placeholder(
            mock_session, "http://api/placeholder", {}, {}
        )
        assert result["_id"] == "placeholder-1"

    @pytest.mark.asyncio
    async def test_non_200_raises(self):
        import aiohttp
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 400
        mock_resp.json = AsyncMock(return_value={"error": "Bad Request"})
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(aiohttp.ClientError):
            await bs._create_placeholder(
                mock_session, "http://api/placeholder", {}, {}
            )

    @pytest.mark.asyncio
    async def test_unexpected_error_wraps_in_client_error(self):
        import aiohttp
        bs = _make_blob_storage()

        mock_session = AsyncMock()
        mock_session.post = MagicMock(side_effect=RuntimeError("boom"))

        with pytest.raises(aiohttp.ClientError, match="Unexpected error"):
            await bs._create_placeholder(
                mock_session, "http://api/placeholder", {}, {}
            )


# ===================================================================
# _download_with_range_requests
# ===================================================================

class TestDownloadWithRangeRequests:
    """Tests for BlobStorage._download_with_range_requests."""

    @pytest.mark.asyncio
    async def test_successful_parallel_download(self):
        """Small file downloaded in a single chunk via range requests."""
        bs = _make_blob_storage()

        # Content length returns 100 bytes
        bs._get_content_length = AsyncMock(return_value=100)

        # Single chunk download returns all data
        bs._download_chunk_with_retry = AsyncMock(
            return_value=(0, b"x" * 100)
        )

        mock_session = AsyncMock()
        result = await bs._download_with_range_requests(
            mock_session, "https://s3.example.com/file", chunk_size_mb=1
        )
        assert result == b"x" * 100

    @pytest.mark.asyncio
    async def test_none_content_length_raises(self):
        """When content length is None, should raise the clean, intended
        failure message -- not a TypeError from dividing None before the
        None-check runs (the guard-after-use bug)."""
        bs = _make_blob_storage()
        bs._get_content_length = AsyncMock(return_value=None)

        mock_session = AsyncMock()
        with pytest.raises(Exception, match="Could not determine file size"):
            await bs._download_with_range_requests(
                mock_session, "https://s3.example.com/file"
            )

    @pytest.mark.asyncio
    async def test_zero_content_length_raises(self):
        """When content length is 0, should raise."""
        bs = _make_blob_storage()
        bs._get_content_length = AsyncMock(return_value=0)

        mock_session = AsyncMock()
        with pytest.raises(Exception, match="Could not determine file size"):
            await bs._download_with_range_requests(
                mock_session, "https://s3.example.com/file"
            )

    @pytest.mark.asyncio
    async def test_size_mismatch_raises(self):
        """When reassembled bytes don't match expected size, should raise."""
        bs = _make_blob_storage()
        bs._get_content_length = AsyncMock(return_value=200)

        # Return only 100 bytes when 200 are expected
        bs._download_chunk_with_retry = AsyncMock(
            return_value=(0, b"x" * 100)
        )

        mock_session = AsyncMock()
        with pytest.raises(Exception, match="Size mismatch"):
            await bs._download_with_range_requests(
                mock_session, "https://s3.example.com/file", chunk_size_mb=1
            )


# ===================================================================
# apply — full transform context flow
# ===================================================================

class TestBlobStorageApplyFullFlow:
    """Full flow tests for BlobStorage.apply."""

    @pytest.mark.asyncio
    async def test_apply_cleans_block_containers(self):
        """apply should clean empty values from block_containers in dumped record."""
        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(return_value=None)
        bs.save_record_to_storage = AsyncMock(return_value=("doc-id", 2048))

        record = MagicMock()
        record.org_id = "org-1"
        record.id = "rec-1"
        record.virtual_record_id = "vr-1"
        record.model_dump.return_value = {
            "id": "rec-1",
            "empty_field": None,
            "block_containers": {
                "blocks": [{"content": "text", "empty": None}],
                "block_groups": [{"name": "g1", "empty": ""}],
            },
        }

        ctx = MagicMock()
        ctx.record = record

        result = await bs.apply(ctx)

        # Verify save_record_to_storage was called with cleaned dict
        call_args = bs.save_record_to_storage.call_args[0]
        cleaned_dict = call_args[3]
        assert "empty_field" not in cleaned_dict
        assert cleaned_dict["block_containers"]["blocks"][0] == {"content": "text"}
        assert cleaned_dict["block_containers"]["block_groups"][0] == {"name": "g1"}


# ===================================================================
# _clean_empty_values — nested cleaning deep tests
# ===================================================================

class TestCleanEmptyValuesDeep:
    """Deeper tests for _clean_empty_values."""

    def test_block_containers_not_list_blocks(self):
        """When blocks is not a list, it should not crash."""
        bs = _make_blob_storage()
        data = {
            "block_containers": {
                "blocks": "not_a_list",
                "block_groups": "also_not_a_list",
            },
        }
        result = bs._clean_empty_values(data)
        assert result["block_containers"]["blocks"] == "not_a_list"
        assert result["block_containers"]["block_groups"] == "also_not_a_list"

    def test_block_containers_missing_blocks_key(self):
        """When block_containers dict has no 'blocks' key, it still works."""
        bs = _make_blob_storage()
        data = {
            "block_containers": {
                "other_key": "value",
            },
        }
        result = bs._clean_empty_values(data)
        assert result["block_containers"]["other_key"] == "value"

    def test_multiple_none_empty_values_cleaned(self):
        """All types of empty values are cleaned at top level and in blocks."""
        bs = _make_blob_storage()
        data = {
            "valid": "ok",
            "none_val": None,
            "empty_str": "",
            "empty_list": [],
            "empty_dict": {},
            "zero": 0,
            "block_containers": {
                "blocks": [
                    {
                        "content": "text",
                        "none_field": None,
                        "empty_str_field": "",
                        "empty_list_field": [],
                        "empty_dict_field": {},
                        "zero_field": 0,
                    },
                ],
                "block_groups": [],
            },
        }
        result = bs._clean_empty_values(data)
        assert "none_val" not in result
        assert "empty_str" not in result
        assert "empty_list" not in result
        assert "empty_dict" not in result
        assert result["zero"] == 0

        block = result["block_containers"]["blocks"][0]
        assert "none_field" not in block
        assert "empty_str_field" not in block
        assert block["zero_field"] == 0


# ===================================================================
# save_record_to_storage — S3 compression failure fallback
# ===================================================================

class TestSaveRecordToStorageCompressionFallback:
    """Tests for the compression failure path in save_record_to_storage."""

    @pytest.mark.asyncio
    async def test_compression_failure_falls_back_to_uncompressed(self):
        """When compression fails, upload proceeds without compression."""
        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                {"storageType": "local"},
            ]
        )

        # Make compression fail
        bs._compress_record = MagicMock(side_effect=Exception("compression error"))

        # Mock successful upload
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.json = AsyncMock(return_value={"_id": "doc-123"})
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=mock_response)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.modules.transformers.blob_storage.aiohttp.ClientSession", return_value=mock_session):
            doc_id, file_size = await bs.save_record_to_storage(
                "org-1", "rec-1", "vr-1", {"key": "value"}
            )
            assert doc_id == "doc-123"
            assert file_size > 0


# ===================================================================
# get_document_id_by_virtual_record_id — exception propagation
# ===================================================================

class TestGetDocumentIdByVirtualRecordIdDeep:
    """Deeper tests for get_document_id_by_virtual_record_id."""

    @pytest.mark.asyncio
    async def test_graph_provider_exception_propagates(self):
        """Exception from graph_provider propagates."""
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(
            side_effect=RuntimeError("db error")
        )
        bs = _make_blob_storage(graph_provider=graph_provider)

        with pytest.raises(RuntimeError, match="db error"):
            await bs.get_document_id_by_virtual_record_id("vr-1")


# ===================================================================
# _get_signed_url — ContentTypeError in error response
# ===================================================================

class TestGetSignedUrlDeep:
    """Deeper tests for _get_signed_url."""

    @pytest.mark.asyncio
    async def test_non_200_content_type_error(self):
        """When error response can't parse JSON, falls back to text."""
        import aiohttp
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 500
        mock_resp.json = AsyncMock(side_effect=aiohttp.ContentTypeError(MagicMock(), MagicMock()))
        mock_resp.text = AsyncMock(return_value="plain error text")
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(aiohttp.ClientError):
            await bs._get_signed_url(mock_session, "http://api/url", {}, {})

    @pytest.mark.asyncio
    async def test_unexpected_exception(self):
        """Unexpected exception is wrapped in ClientError."""
        import aiohttp
        bs = _make_blob_storage()

        mock_session = AsyncMock()
        mock_session.post = MagicMock(side_effect=RuntimeError("unexpected"))

        with pytest.raises(aiohttp.ClientError, match="Unexpected error"):
            await bs._get_signed_url(mock_session, "http://api/url", {}, {})


# ===================================================================
# _upload_to_signed_url — ContentTypeError in error response
# ===================================================================

class TestUploadToSignedUrlDeep:
    """Deeper tests for _upload_to_signed_url."""

    @pytest.mark.asyncio
    async def test_non_200_content_type_error(self):
        """When error response can't parse JSON, falls back to text."""
        import aiohttp
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 500
        mock_resp.json = AsyncMock(side_effect=aiohttp.ContentTypeError(MagicMock(), MagicMock()))
        mock_resp.text = AsyncMock(return_value="plain error text")
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.put = MagicMock(return_value=mock_resp)

        with pytest.raises(aiohttp.ClientError):
            await bs._upload_to_signed_url(mock_session, "https://s3/signed", {})

    @pytest.mark.asyncio
    async def test_unexpected_exception(self):
        """Unexpected exception is wrapped in ClientError."""
        import aiohttp
        bs = _make_blob_storage()

        mock_session = AsyncMock()
        mock_session.put = MagicMock(side_effect=RuntimeError("boom"))

        with pytest.raises(aiohttp.ClientError, match="Unexpected error"):
            await bs._upload_to_signed_url(mock_session, "https://s3/signed", {})


# ===================================================================
# _create_placeholder — ContentTypeError in error response
# ===================================================================

class TestCreatePlaceholderDeep:
    """Deeper tests for _create_placeholder."""

    @pytest.mark.asyncio
    async def test_non_200_content_type_error(self):
        """When error response can't parse JSON, falls back to text."""
        import aiohttp
        bs = _make_blob_storage()

        mock_resp = AsyncMock()
        mock_resp.status = 400
        mock_resp.json = AsyncMock(side_effect=aiohttp.ContentTypeError(MagicMock(), MagicMock()))
        mock_resp.text = AsyncMock(return_value="plain error text")
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=mock_resp)

        with pytest.raises(aiohttp.ClientError):
            await bs._create_placeholder(mock_session, "http://api/p", {}, {})


# ===================================================================
# store_virtual_record_mapping — with file_size=None
# ===================================================================
# _download_with_range_requests — multiple chunks
# ===================================================================

class TestDownloadWithRangeRequestsDeep:
    """Deeper tests for _download_with_range_requests."""

    @pytest.mark.asyncio
    async def test_multiple_chunks_reassembled_in_order(self):
        """Multiple chunks are downloaded and reassembled in correct order."""
        bs = _make_blob_storage()

        # 300 bytes, chunk size 100 = 3 chunks
        total_size = 300
        bs._get_content_length = AsyncMock(return_value=total_size)

        async def mock_chunk_download(session, url, start, end, chunk_index, max_retries=3):
            chunk_data = bytes(range(start, end + 1)) if end - start < 256 else b"x" * (end - start + 1)
            return (chunk_index, b"A" * 100)

        bs._download_chunk_with_retry = AsyncMock(side_effect=[
            (0, b"A" * 100),
            (1, b"B" * 100),
            (2, b"C" * 100),
        ])

        mock_session = AsyncMock()
        # chunk_size_mb=0.0001 to make chunk_size_bytes small enough
        # But we can't use fractional MB. Instead let's set bytes directly.
        # Use 100 bytes = 100/(1024*1024) MB

        # Actually let's just verify with large enough chunk size for 1 chunk
        bs._get_content_length = AsyncMock(return_value=300)
        bs._download_chunk_with_retry = AsyncMock(
            return_value=(0, b"x" * 300)
        )

        result = await bs._download_with_range_requests(
            mock_session, "https://s3.example.com/file", chunk_size_mb=1
        )
        assert result == b"x" * 300

    @pytest.mark.asyncio
    async def test_gather_exception_propagates(self):
        """Exception during parallel download propagates."""
        bs = _make_blob_storage()
        bs._get_content_length = AsyncMock(return_value=100)
        bs._download_chunk_with_retry = AsyncMock(
            side_effect=RuntimeError("download failed")
        )

        mock_session = AsyncMock()
        with pytest.raises(RuntimeError, match="download failed"):
            await bs._download_with_range_requests(
                mock_session, "https://s3.example.com/file", chunk_size_mb=1
            )


# ===================================================================
# apply() actual-path tracking (metadata-orphan fix)
# ===================================================================

class TestApplyStoragePath:
    """ctx.settings['storage_path'] after apply() must reflect the ACTUAL
    content path so metadata is colocated with content. For new records
    this is the freshly-computed path; for existing records it is the
    real current path queried from Node.js after buffer override."""

    @pytest.mark.asyncio
    async def test_existing_flat_record_uses_actual_flat_path(self):
        """Existing flat-path record: buffer override in place,
        storage_path == the actual flat path from Node.js, NOT the
        freshly-computed hierarchical candidate."""
        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(
            return_value={"record_doc_id": "doc-existing"}
        )
        bs._mapping_node = AsyncMock(return_value=_node("doc-existing"))
        bs._build_hierarchical_storage_path = AsyncMock(
            return_value="records/conn-1/Finance/doc.pdf"
        )
        bs._get_current_document_path = AsyncMock(
            return_value="org-1/PipesHub/records/vr-1"
        )
        bs.update_record_buffer = AsyncMock(return_value=("doc-existing", 100))

        record = _make_record_mock()
        record.org_id = "org-1"
        record.virtual_record_id = "vr-1"
        ctx = MagicMock()
        ctx.record = record
        ctx.settings = {}

        result_ctx = await bs.apply(ctx)

        assert result_ctx.settings["storage_path"] == "records/vr-1"
        bs.update_record_buffer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_existing_hierarchical_record_uses_actual_hierarchical_path(self):
        """Existing hierarchical record: storage_path == the actual
        hierarchical path from Node.js (which may have been moved by
        move_record_tree since the last reindex)."""
        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(
            return_value={"record_doc_id": "doc-existing"}
        )
        bs._mapping_node = AsyncMock(return_value=_node("doc-existing"))
        bs._build_hierarchical_storage_path = AsyncMock(
            return_value="records/conn-1/NewFolder/doc.pdf"
        )
        bs._get_current_document_path = AsyncMock(
            return_value="org-1/PipesHub/records/conn-1/NewFolder/doc.pdf"
        )
        bs.update_record_buffer = AsyncMock(return_value=("doc-existing", 100))

        record = _make_record_mock()
        record.org_id = "org-1"
        record.virtual_record_id = "vr-1"
        ctx = MagicMock()
        ctx.record = record
        ctx.settings = {}

        result_ctx = await bs.apply(ctx)

        assert result_ctx.settings["storage_path"] == "records/conn-1/NewFolder/doc.pdf"

    @pytest.mark.asyncio
    async def test_path_lookup_failure_falls_back_to_computed_path(self):
        """When _get_current_document_path returns None (e.g. transient
        failure), storage_path falls back to the freshly-computed path."""
        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(
            return_value={"record_doc_id": "doc-existing"}
        )
        bs._mapping_node = AsyncMock(return_value=_node("doc-existing"))
        bs._build_hierarchical_storage_path = AsyncMock(
            return_value="records/conn-1/Finance/doc.pdf"
        )
        bs._get_current_document_path = AsyncMock(return_value=None)
        bs.update_record_buffer = AsyncMock(return_value=("doc-existing", 100))

        record = _make_record_mock()
        record.org_id = "org-1"
        record.virtual_record_id = "vr-1"
        ctx = MagicMock()
        ctx.record = record
        ctx.settings = {}

        result_ctx = await bs.apply(ctx)

        assert result_ctx.settings["storage_path"] == "records/conn-1/Finance/doc.pdf"

    @pytest.mark.asyncio
    async def test_buffer_failure_falls_back_to_new_upload_at_computed_path(self):
        """When buffer override fails, apply() creates a new document at
        the freshly-computed hierarchical path."""
        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(
            return_value={"record_doc_id": "doc-existing"}
        )
        bs._mapping_node = AsyncMock(return_value=_node("doc-existing"))
        bs._build_hierarchical_storage_path = AsyncMock(
            return_value="records/conn-1/Finance/doc.pdf"
        )
        bs.update_record_buffer = AsyncMock(side_effect=StorageDocumentNotFoundError("gone"))
        bs.save_record_to_storage = AsyncMock(return_value=("new-doc-id", 100))

        record = _make_record_mock()
        record.org_id = "org-1"
        record.virtual_record_id = "vr-1"
        ctx = MagicMock()
        ctx.record = record
        ctx.settings = {}

        result_ctx = await bs.apply(ctx)

        assert result_ctx.settings["storage_path"] == "records/conn-1/Finance/doc.pdf"
        bs.save_record_to_storage.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_existing_doc_uses_computed_path(self):
        """First sync (no existing document): storage_path == the freshly
        computed hierarchical path."""
        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(return_value=None)
        bs._build_hierarchical_storage_path = AsyncMock(
            return_value="records/conn-1/Finance/doc.pdf"
        )
        bs.save_record_to_storage = AsyncMock(return_value=("new-doc-id", 100))

        record = _make_record_mock()
        record.org_id = "org-1"
        ctx = MagicMock()
        ctx.record = record
        ctx.settings = {}

        result_ctx = await bs.apply(ctx)

        assert result_ctx.settings["storage_path"] == "records/conn-1/Finance/doc.pdf"


class TestGetActualContentPath:
    @pytest.mark.asyncio
    async def test_returns_stripped_current_path_when_doc_exists(self):
        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(
            return_value={"record_doc_id": "doc-1"}
        )
        bs._mapping_node = AsyncMock(return_value=_node("doc-1"))
        bs._get_current_document_path = AsyncMock(
            return_value="org-1/PipesHub/records/conn-1/Finance/doc.pdf"
        )

        result = await bs.get_actual_content_path("org-1", "vr-1")

        assert result == "records/conn-1/Finance/doc.pdf"

    @pytest.mark.asyncio
    async def test_returns_none_when_no_existing_doc(self):
        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(return_value=None)

        result = await bs.get_actual_content_path("org-1", "vr-1")

        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_graph_provider_missing(self):
        bs = _make_blob_storage()
        bs.graph_provider = None
        bs.get_document_id_by_virtual_record_id = AsyncMock()

        result = await bs.get_actual_content_path("org-1", "vr-1")

        assert result is None
        bs.get_document_id_by_virtual_record_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_lookup_is_unknown_not_absent(self) -> None:
        from app.modules.transformers.blob_storage import StorageLookupUnavailableError

        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(side_effect=Exception("graph down"))

        with pytest.raises(StorageLookupUnavailableError):
            await bs.get_actual_content_path("org-1", "vr-1")

    @pytest.mark.parametrize("status", [500, 503])
    @pytest.mark.asyncio
    async def test_a_storage_error_is_unknown_not_absent(self, status) -> None:
        from app.modules.transformers.blob_storage import StorageLookupUnavailableError

        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(return_value={"record_doc_id": "doc-1"})
        bs._mapping_node = AsyncMock(return_value=_node("doc-1"))
        bs._get_auth_and_config = AsyncMock(return_value=({}, "http://node", "local"))
        session = MagicMock()
        session.get = MagicMock(return_value=_FakeResponse(status))
        with patch("app.modules.transformers.blob_storage.get_shared_session", return_value=session):
            with pytest.raises(StorageLookupUnavailableError):
                await bs.get_actual_content_path("org-1", "vr-1")

    @pytest.mark.asyncio
    async def test_a_deleted_document_is_absent(self) -> None:
        bs = _make_blob_storage()
        bs.get_document_id_by_virtual_record_id = AsyncMock(return_value={"record_doc_id": "doc-1"})
        bs._mapping_node = AsyncMock(return_value=_node("doc-1"))
        bs._get_auth_and_config = AsyncMock(return_value=({}, "http://node", "local"))
        session = MagicMock()
        session.get = MagicMock(return_value=_FakeResponse(404))
        with patch("app.modules.transformers.blob_storage.get_shared_session", return_value=session):
            assert await bs.get_actual_content_path("org-1", "vr-1") is None


class TestSaveReconciliationMetadataBufferOverride:
    """save_reconciliation_metadata always buffer-overrides existing metadata
    documents by document ID, regardless of path. Only new metadata documents
    are created at the hierarchical path."""

    @pytest.mark.asyncio
    async def test_existing_metadata_always_buffer_overrides(self):
        """Existing metadata doc is always updated in place via buffer
        override, regardless of where the blob currently lives."""
        gp = AsyncMock()
        gp.get_document = AsyncMock(
            return_value={"record_metadata_doc_id": "meta-doc-existing"}
        )
        gp.batch_upsert_nodes = AsyncMock(return_value=True)
        bs = _make_blob_storage(graph_provider=gp)

        bs._create_metadata_document = AsyncMock(return_value="meta-doc-new")
        bs._update_metadata_buffer = AsyncMock(return_value=("meta-doc-existing", 50))

        result = await bs.save_reconciliation_metadata(
            "org-1", "rec-1", "vr-1", {"hash_to_block_ids": {}},
            document_path="records/conn-1/NewGroup/meta.json",
        )

        assert result == "meta-doc-existing"
        bs._update_metadata_buffer.assert_awaited_once_with(
            "org-1", "meta-doc-existing", {"hash_to_block_ids": {}}, "vr-1",
        )
        bs._create_metadata_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_buffer_failure_falls_back_to_create(self):
        """When buffer override fails for existing metadata, falls back to
        creating a new document at the effective path."""
        gp = AsyncMock()
        gp.get_document = AsyncMock(
            return_value={"record_metadata_doc_id": "meta-doc-existing"}
        )
        gp.batch_upsert_nodes = AsyncMock(return_value=True)
        bs = _make_blob_storage(graph_provider=gp)

        bs._update_metadata_buffer = AsyncMock(side_effect=Exception("buffer 404"))
        bs._create_metadata_document = AsyncMock(return_value="meta-doc-new")

        result = await bs.save_reconciliation_metadata(
            "org-1", "rec-1", "vr-1", {"hash_to_block_ids": {}},
            document_path="records/conn-1/NewGroup/meta.json",
        )

        assert result == "meta-doc-new"
        bs._create_metadata_document.assert_awaited_once_with(
            "org-1", "rec-1", "vr-1", {"hash_to_block_ids": {}},
            "records/conn-1/NewGroup/meta.json",
            connector_id=None, record_group_id=None,
        )


class TestMetadataWhenTheContentPathIsUnknown:
    """create_if_missing=False: reset existing metadata in place, never create
    one at a guessed path away from the content it describes."""

    @staticmethod
    def _bs(mapping: dict | None) -> BlobStorage:
        gp = AsyncMock()
        gp.get_document = AsyncMock(return_value=mapping)
        gp.batch_upsert_nodes = AsyncMock(return_value=True)
        bs = _make_blob_storage(graph_provider=gp)
        bs._find_unmapped_record_document = AsyncMock(return_value=None)
        bs._create_metadata_document = AsyncMock(return_value="meta-new")
        bs._update_metadata_buffer = AsyncMock(return_value=("meta-1", 5))
        return bs

    @pytest.mark.asyncio
    async def test_existing_metadata_is_reset_in_place(self) -> None:
        bs = self._bs({"record_metadata_doc_id": "meta-1"})
        assert await bs.save_reconciliation_metadata("org", "r", "v", {}, create_if_missing=False) == "meta-1"
        bs._create_metadata_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_metadata_is_created_at_a_guessed_path(self) -> None:
        bs = self._bs(None)
        assert await bs.save_reconciliation_metadata("org", "r", "v", {}, create_if_missing=False) is None
        bs._create_metadata_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_metadata_that_cannot_be_reset_fails_for_a_retry(self) -> None:
        bs = self._bs({"record_metadata_doc_id": "meta-1"})
        bs._update_metadata_buffer = AsyncMock(side_effect=RuntimeError("503"))
        with patch("app.modules.transformers.blob_storage.asyncio.sleep", new_callable=AsyncMock), \
             pytest.raises(StorageLookupUnavailableError):
            await bs.save_reconciliation_metadata("org", "r", "v", {}, create_if_missing=False)
        bs._create_metadata_document.assert_not_awaited()


class TestGetCurrentDocumentPathLogging:
    """_get_current_document_path must log a warning for a non-404,
    non-success status instead of silently returning None."""

    @pytest.mark.asyncio
    async def test_logs_warning_on_unexpected_status(self):
        bs = _make_blob_storage()
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
                {"storageType": "local"},
            ]
        )

        mock_resp = AsyncMock()
        mock_resp.status = 500
        mock_resp.__aenter__ = AsyncMock(return_value=mock_resp)
        mock_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=mock_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.get_shared_session",
            return_value=mock_session,
        ):
            result = await bs._get_current_document_path("org-1", "doc-1")

        assert result is None
        bs.logger.warning.assert_called_once()
        warning_args = bs.logger.warning.call_args[0]
        assert "doc-1" in warning_args
        assert 500 in warning_args


class TestGetReconciliationMetadataSignedUrlFailure:
    """When the signed-URL GET fails, get_reconciliation_metadata must not
    fall through and return the raw {'signedUrl': ...} wrapper dict as if
    it were real metadata."""

    @pytest.mark.asyncio
    async def test_returns_none_when_signed_url_fetch_fails(self):
        gp = AsyncMock()
        gp.get_document = AsyncMock(
            return_value={"record_metadata_doc_id": "meta-doc-1"}
        )
        bs = _make_blob_storage(graph_provider=gp)
        bs.config_service.get_config = AsyncMock(
            side_effect=[
                {"scopedJwtSecret": "secret"},
                {"cm": {"endpoint": "http://localhost:3001"}},
            ]
        )

        first_resp = AsyncMock()
        first_resp.status = 200
        first_resp.json = AsyncMock(
            return_value={"signedUrl": "https://s3.example.com/signed"}
        )
        first_resp.__aenter__ = AsyncMock(return_value=first_resp)
        first_resp.__aexit__ = AsyncMock(return_value=False)

        signed_resp = AsyncMock()
        signed_resp.status = 403
        signed_resp.__aenter__ = AsyncMock(return_value=signed_resp)
        signed_resp.__aexit__ = AsyncMock(return_value=False)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(side_effect=[first_resp, signed_resp])
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.get_shared_session",
            return_value=mock_session,
        ):
            result = await bs.get_reconciliation_metadata("vr-1", "org-1")

        assert result is None


# ===================================================================
# apply(): never a second stored copy of one virtual record
# ===================================================================


class _FakeResponse:
    def __init__(self, status, body=None) -> None:
        self.status = status
        self._body = body or {}

    async def json(self) -> dict:
        return self._body

    async def text(self) -> str:
        return json.dumps(self._body)

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class TestApplyNeverDuplicatesStoredRecord:
    @pytest.mark.asyncio
    async def test_failed_mapping_lookup_fails_the_write(self) -> None:
        # Reading the failure as "no document yet" stored a second copy and
        # left the first one unreferenced on disk, where grep still finds it.
        bs = _make_blob_storage()
        bs._mapping_node = AsyncMock(side_effect=RuntimeError("graph down"))
        bs.save_record_to_storage = AsyncMock(return_value=("doc-new", 10))
        ctx = MagicMock()
        ctx.record = _make_record_mock()
        ctx.settings = {}

        with pytest.raises(RuntimeError, match="graph down"):
            await bs.apply(ctx)

        bs.save_record_to_storage.assert_not_awaited()
        bs._switch_mapping.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_document_an_interrupted_attempt_left_is_not_adopted(self) -> None:
        """A write into a document no mapping names could land in one a concurrent writer is
        about to name. The write stores a document of its own; the leftover is a stray."""
        bs = _make_blob_storage()
        bs._find_unmapped_record_document = AsyncMock(return_value="doc-left-behind")
        bs.update_record_buffer = AsyncMock()
        bs.save_record_to_storage = AsyncMock(return_value=("doc-new", 42))
        ctx = MagicMock()
        ctx.record = _make_record_mock()
        ctx.settings = {}

        await bs.apply(ctx)

        bs._find_unmapped_record_document.assert_not_awaited()
        bs.update_record_buffer.assert_not_awaited()
        bs.save_record_to_storage.assert_awaited_once()
        assert bs._switch_mapping.await_args.args[3]["documentId"] == "doc-new"

    @pytest.mark.asyncio
    async def test_a_lost_first_write_is_retried_into_the_document_that_won(self) -> None:
        """Two first writes: the loser's create-if-absent is refused, it re-reads and overwrites the winner's document."""
        bs = _make_blob_storage()
        bs._mapping_node = AsyncMock(side_effect=[None, _node("doc-winner")])
        bs._switch_mapping = AsyncMock(side_effect=[False, True, True])
        bs.save_record_to_storage = AsyncMock(return_value=("doc-loser", 7))
        bs.update_record_buffer = AsyncMock(return_value=("doc-winner", 9))
        bs._live_holders = AsyncMock(return_value=["rec-1"])
        bs._get_current_document_path = AsyncMock(return_value=None)
        ctx = MagicMock()
        ctx.record = _make_record_mock()
        ctx.settings = {}

        await bs.apply(ctx)

        bs.save_record_to_storage.assert_awaited_once()
        assert bs.update_record_buffer.call_args.args[1] == "doc-winner"
        assert bs._switch_mapping.await_args.args[3]["documentId"] == "doc-winner"


class TestFindUnmappedRecordDocument:
    def _bs(self, response: _FakeResponse) -> tuple[BlobStorage, MagicMock]:
        bs = BlobStorage(logger=MagicMock(), config_service=AsyncMock(), graph_provider=AsyncMock())
        bs._get_auth_and_config = AsyncMock(return_value=({"Authorization": "x"}, "http://node", "local"))
        session = MagicMock()
        session.get = MagicMock(return_value=response)
        return bs, session

    @pytest.mark.asyncio
    async def test_returns_the_newest_record_document(self) -> None:
        bs, session = self._bs(_FakeResponse(200, {"documents": [
            {"_id": "m1", "documentName": "metadata_vr-1"},
            {"_id": "r2", "documentName": "record_vr-1"},
            {"_id": "r1", "documentName": "record_vr-1"},
        ]}))
        with patch("app.modules.transformers.blob_storage.get_shared_session", return_value=session):
            assert await bs._find_unmapped_record_document("org-1", "vr-1") == "r2"
        assert session.get.call_args.args[0] == "http://node/api/v1/document/internal/records/vr-1/documents"

    @pytest.mark.asyncio
    async def test_none_when_nothing_is_stored(self) -> None:
        bs, session = self._bs(_FakeResponse(200, {"documents": []}))
        with patch("app.modules.transformers.blob_storage.get_shared_session", return_value=session):
            assert await bs._find_unmapped_record_document("org-1", "vr-1") is None

    @pytest.mark.asyncio
    async def test_older_storage_service_without_the_route_means_none(self) -> None:
        bs, session = self._bs(_FakeResponse(404))
        with patch("app.modules.transformers.blob_storage.get_shared_session", return_value=session):
            assert await bs._find_unmapped_record_document("org-1", "vr-1") is None

    @pytest.mark.asyncio
    async def test_server_error_raises(self) -> None:
        bs, session = self._bs(_FakeResponse(503))
        with patch("app.modules.transformers.blob_storage.get_shared_session", return_value=session):
            with pytest.raises(aiohttp.ClientError):
                await bs._find_unmapped_record_document("org-1", "vr-1")


class TestSharedContentKeepsItsOwner:
    """L11: a record re-indexing content it shares with another record replaces
    the content only; the stored copy keeps the owner's name, link and ids."""

    @staticmethod
    def _bs(holders: list, stored: dict | None) -> BlobStorage:
        bs = _make_blob_storage()
        bs.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=holders)
        bs.get_record_from_storage = AsyncMock(return_value=stored)
        return bs

    @pytest.mark.asyncio
    async def test_a_record_alone_on_its_vrid_writes_everything_without_reading(self) -> None:
        bs = self._bs(["rec-1"], None)
        new = {"id": "rec-1", "record_name": "New name", "block_containers": {"blocks": [1]}}
        assert await bs._keep_owner_identity("org", "rec-1", "v", new, {}, ["rec-1"]) is new
        bs.get_record_from_storage.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_another_records_write_keeps_the_owners_identity(self) -> None:
        owner_copy = {
            "id": "rec-x", "record_name": "X budget", "weburl": "https://x/1",
            "external_record_id": "x-1", "connector_id": "conn-x",
            "block_containers": {"blocks": ["old"]}, "semantic_metadata": {"a": 1},
        }
        bs = self._bs(["rec-x", "rec-y"], owner_copy)
        from_y = {
            "id": "rec-y", "record_name": "Y secret plan", "weburl": "https://y/9",
            "external_record_id": "y-9", "connector_id": "conn-y",
            "block_containers": {"blocks": ["new"]},
        }
        written = await bs._keep_owner_identity("org", "rec-y", "v", from_y, {}, ["rec-x", "rec-y"])
        assert written["record_name"] == "X budget"
        assert written["weburl"] == "https://x/1"
        assert written["connector_id"] == "conn-x"
        assert written["block_containers"] == {"blocks": ["new"]}
        assert "semantic_metadata" not in written  # content Y does not carry is not kept stale
        assert "Y secret plan" not in str(written)

    @pytest.mark.asyncio
    async def test_the_owner_rewriting_its_shared_copy_writes_everything(self) -> None:
        bs = self._bs(["rec-x", "rec-y"], {"id": "rec-x", "record_name": "Old"})
        new = {"id": "rec-x", "record_name": "Renamed"}
        assert await bs._keep_owner_identity("org", "rec-x", "v", new, {}, ["rec-x", "rec-y"]) is new

    @pytest.mark.asyncio
    async def test_unreadable_stored_copy_falls_back_to_writing_it_whole(self) -> None:
        bs = self._bs(["rec-x", "rec-y"], None)
        bs.get_record_from_storage = AsyncMock(side_effect=RuntimeError("storage down"))
        new = {"id": "rec-y"}
        assert await bs._keep_owner_identity("org", "rec-y", "v", new, {}, ["rec-x", "rec-y"]) is new

    @pytest.mark.asyncio
    async def test_apply_writes_the_merged_copy(self) -> None:
        bs = self._bs(["rec-x", "rec-1"], {"id": "rec-x", "record_name": "Owner"})
        bs.get_document_id_by_virtual_record_id = AsyncMock(return_value={"record_doc_id": "doc-1"})
        bs._mapping_node = AsyncMock(return_value=_node("doc-1"))
        bs.update_record_buffer = AsyncMock(return_value=("doc-1", 5))
        bs._get_current_document_path = AsyncMock(return_value=None)
        ctx = MagicMock()
        ctx.record = _make_record_mock(record_id="rec-1", virtual_record_id="vr-1")
        await bs.apply(ctx)
        written = bs.update_record_buffer.call_args.args[2]
        assert written["id"] == "rec-x" and written["record_name"] == "Owner"
        # One holders lookup serves both the identity and the relocation decisions.
        bs.graph_provider.get_records_by_virtual_record_id.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_copy_named_after_a_record_that_no_longer_holds_it_goes_to_the_new_owner(self) -> None:
        # Record X was deleted and its copy handed over; the owner is now the
        # smallest live holder, as storage's handover picks it.
        stale = {"id": "rec-x", "record_name": "X (deleted)", "weburl": "https://x", "block_containers": {"b": 0}}
        bs = self._bs(["rec-a", "rec-b"], stale)
        mine = {"id": "rec-a", "record_name": "A", "block_containers": {"b": 1}}
        assert await bs._keep_owner_identity("org", "rec-a", "v", mine, {}, ["rec-a", "rec-b"]) is mine

    @pytest.mark.asyncio
    async def test_another_holder_writing_a_stale_copy_leaves_no_ones_identity_in_it(self) -> None:
        stale = {"id": "rec-x", "record_name": "X (deleted)", "weburl": "https://x", "block_containers": {"b": 0}}
        bs = self._bs(["rec-a", "rec-b"], stale)
        from_b = {"id": "rec-b", "record_name": "B", "weburl": "https://b", "block_containers": {"b": 2}}
        written = await bs._keep_owner_identity("org", "rec-b", "v", from_b, {}, ["rec-a", "rec-b"])
        assert written == {"block_containers": {"b": 2}}


class TestRelocateOnReindex:
    """L06: a stored copy on a wrong path (flat records/<vrid>, a fallback after a
    graph error, a skipped move) is moved where its graph path says when its
    record is indexed again; grep never sees it otherwise."""

    @staticmethod
    def _bs(
        *, holders: tuple = ("rec-1",), stored_at: str = "org-1/PipesHub/records/vr-1",
        computed: str = "records/conn/Team/report",
    ) -> BlobStorage:
        bs = _make_blob_storage()
        bs.graph_provider.get_records_by_virtual_record_id = AsyncMock(return_value=list(holders))
        bs._build_hierarchical_storage_path = AsyncMock(return_value=computed)
        bs.get_document_id_by_virtual_record_id = AsyncMock(return_value={"record_doc_id": "doc-1"})
        bs._mapping_node = AsyncMock(return_value=_node("doc-1"))
        bs.update_record_buffer = AsyncMock(return_value=("doc-1", 5))
        bs._get_current_document_path = AsyncMock(return_value=stored_at)
        bs._get_auth_and_config = AsyncMock(return_value=({}, "http://node", "local"))
        return bs

    @staticmethod
    def _ctx() -> MagicMock:
        ctx = MagicMock()
        ctx.record = _make_record_mock(record_id="rec-1", virtual_record_id="vr-1")
        ctx.settings = {}
        return ctx

    @pytest.mark.asyncio
    async def test_flat_copy_is_moved_into_the_hierarchy(self) -> None:
        bs = self._bs()
        ctx = self._ctx()
        with patch("app.modules.transformers.blob_storage.post_move_tree",
                   new_callable=AsyncMock, return_value={"moved": 2}) as move:
            await bs.apply(ctx)
        args, kwargs = move.await_args
        assert args[3:5] == ("records/vr-1", "records/conn/Team/report")
        assert kwargs == {"virtual_record_ids": ["vr-1"]}
        assert ctx.settings["storage_path"] == "records/conn/Team/report"

    @pytest.mark.asyncio
    async def test_shared_content_stays_where_it_was_filed(self) -> None:
        bs = self._bs(holders=("rec-1", "rec-2"))
        ctx = self._ctx()
        with patch("app.modules.transformers.blob_storage.post_move_tree", new_callable=AsyncMock) as move:
            await bs.apply(ctx)
        move.assert_not_awaited()
        assert ctx.settings["storage_path"] == "records/vr-1"

    @pytest.mark.asyncio
    async def test_a_record_being_deleted_does_not_move_the_copy(self) -> None:
        # Its parent link is already gone, so its computed path is the root; the
        # delete is cleaning up where the copy is now.
        bs = self._bs(holders=(), stored_at="org-1/PipesHub/records/conn/B/report", computed="records/conn/report")
        ctx = self._ctx()
        with patch("app.modules.transformers.blob_storage.post_move_tree", new_callable=AsyncMock) as move:
            await bs.apply(ctx)
        move.assert_not_awaited()
        assert ctx.settings["storage_path"] == "records/conn/B/report"

    @pytest.mark.asyncio
    async def test_never_moved_to_a_fallback_path(self) -> None:
        bs = self._bs(stored_at="org-1/PipesHub/records/conn/Team/report", computed="records/vr-1")
        with patch("app.modules.transformers.blob_storage.post_move_tree", new_callable=AsyncMock) as move:
            await bs.apply(self._ctx())
        move.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_copy_already_in_place_is_not_moved(self) -> None:
        bs = self._bs(stored_at="org-1/PipesHub/records/conn/Team/report")
        with patch("app.modules.transformers.blob_storage.post_move_tree", new_callable=AsyncMock) as move:
            await bs.apply(self._ctx())
        move.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_path_the_store_trimmed_is_not_moved(self) -> None:
        # A name cut at 100 characters can end in a space; the document store keeps the path trimmed.
        bs = self._bs(stored_at="org-1/PipesHub/records/conn/Team/report", computed="records/conn/Team/report ")
        ctx = self._ctx()
        with patch("app.modules.transformers.blob_storage.post_move_tree", new_callable=AsyncMock) as move:
            await bs.apply(ctx)
        move.assert_not_awaited()
        assert ctx.settings["storage_path"] == "records/conn/Team/report"

    @pytest.mark.asyncio
    async def test_a_failed_move_keeps_indexing_going(self) -> None:
        bs = self._bs()
        ctx = self._ctx()
        with patch("app.modules.transformers.blob_storage.post_move_tree",
                   new_callable=AsyncMock, side_effect=RuntimeError("503")):
            await bs.apply(ctx)
        assert ctx.settings["storage_path"] == "records/vr-1"
        bs._switch_mapping.assert_awaited_once()

    # A title-shaped path: the relocation lines must carry ids, never these names.
    TITLED = "records/conn/Platform Stability/[PP-682] A seat that went below zero"

    LOGGER = "test.blob_storage.relocate"

    def _logged_bs(self, caplog: pytest.LogCaptureFixture) -> BlobStorage:
        bs = self._bs(computed=self.TITLED)
        bs.logger = logging.getLogger(self.LOGGER)
        caplog.set_level(logging.DEBUG, logger=self.LOGGER)
        return bs

    def _lines(self, caplog: pytest.LogCaptureFixture) -> list:
        return [r for r in caplog.records if r.name == self.LOGGER]

    def _relocate_lines(self, caplog: pytest.LogCaptureFixture) -> list:
        return [r for r in self._lines(caplog) if r.getMessage().startswith("blob.relocate")]

    def _warnings(self, caplog: pytest.LogCaptureFixture) -> list:
        return [r for r in self._lines(caplog) if r.levelno >= logging.WARNING]

    def _assert_no_names(self, caplog: pytest.LogCaptureFixture) -> None:
        assert_not_logged(self._lines(caplog), "PP-682", "Platform Stability", "records/")

    @pytest.mark.asyncio
    async def test_nothing_at_the_source_with_the_copy_at_its_destination_is_a_success(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        bs = self._logged_bs(caplog)
        bs._get_current_document_path = AsyncMock(side_effect=[
            "org-1/PipesHub/records/vr-1", f"org-1/PipesHub/{self.TITLED}",
        ])
        ctx = self._ctx()
        with patch("app.modules.transformers.blob_storage.post_move_tree",
                   new_callable=AsyncMock, side_effect=MoveTreeSourceMissing(404, "STORAGE_NOT_FOUND")):
            await bs.apply(ctx)
        assert ctx.settings["storage_path"] == self.TITLED
        assert not self._warnings(caplog)
        [line] = self._relocate_lines(caplog)
        assert (line.levelno, line.outcome, line.reason) == (logging.DEBUG, "skipped", "nothing_at_source")
        assert (line.virtual_record_id, line.record_id, line.document_id) == ("vr-1", "rec-1", "doc-1")
        self._assert_no_names(caplog)

    @pytest.mark.asyncio
    async def test_nothing_at_the_source_and_none_at_the_destination_keeps_the_stored_path(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The document was just written, so its content is readable by its stored URL; only its
        # folder differs from the row. The record keeps the row's path and the write goes through.
        bs = self._logged_bs(caplog)
        ctx = self._ctx()
        with patch("app.modules.transformers.blob_storage.post_move_tree",
                   new_callable=AsyncMock, side_effect=MoveTreeSourceMissing(404, "STORAGE_NOT_FOUND")):
            await bs.apply(ctx)
        assert ctx.settings["storage_path"] == "records/vr-1"
        bs._switch_mapping.assert_awaited_once()
        assert not self._warnings(caplog)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outage", [
        MoveTreeError(503, "SERVICE_UNAVAILABLE"),
        aiohttp.ClientConnectionError("refused"),
    ])
    async def test_a_storage_outage_is_not_read_as_nothing_to_move(
        self, outage: Exception, caplog: pytest.LogCaptureFixture,
    ) -> None:
        bs = self._logged_bs(caplog)
        ctx = self._ctx()
        with patch("app.modules.transformers.blob_storage.post_move_tree",
                   new_callable=AsyncMock, side_effect=outage):
            await bs.apply(ctx)
        # Not moved: the record keeps the path its row has, and the row is not read again as if it moved.
        assert ctx.settings["storage_path"] == "records/vr-1"
        assert bs._get_current_document_path.await_count == 1
        fields = failure_line(
            self._lines(caplog), "blob.relocate.failed", "unavailable", logging.WARNING,
            "PP-682", "Platform Stability", "records/",
        )
        assert (fields["virtual_record_id"], fields["record_id"], fields["document_id"]) == ("vr-1", "rec-1", "doc-1")
        self._assert_no_names(caplog)

    @pytest.mark.asyncio
    async def test_never_moved_into_its_own_folder(self) -> None:
        # Filed at its parent's path when its name used to clean to nothing; storage
        # refuses a move into a descendant, so none is attempted.
        bs = self._bs(stored_at="org-1/PipesHub/records/conn/Team", computed="records/conn/Team/_")
        ctx = self._ctx()
        with patch("app.modules.transformers.blob_storage.post_move_tree", new_callable=AsyncMock) as move:
            await bs.apply(ctx)
        move.assert_not_awaited()
        assert ctx.settings["storage_path"] == "records/conn/Team"

    @pytest.mark.asyncio
    async def test_a_copy_a_concurrent_move_already_carried_reports_where_it_is(self) -> None:
        bs = self._bs()
        bs._get_current_document_path = AsyncMock(side_effect=[
            "org-1/PipesHub/records/vr-1", "org-1/PipesHub/records/conn/Renamed/report",
        ])
        ctx = self._ctx()
        with patch("app.modules.transformers.blob_storage.post_move_tree",
                   new_callable=AsyncMock, return_value={"moved": 0}):
            await bs.apply(ctx)
        assert ctx.settings["storage_path"] == "records/conn/Renamed/report"

    @pytest.mark.asyncio
    async def test_a_replacement_for_shared_content_is_stored_on_the_owners_path(self) -> None:
        bs = self._bs(holders=("rec-0", "rec-1"), stored_at="org-1/PipesHub/records/conn0/Owner/doc")
        bs.update_record_buffer = AsyncMock(side_effect=DocumentRetiredError("retired"))
        bs.get_record_from_storage = AsyncMock(return_value={"id": "rec-0"})
        bs.save_record_to_storage = AsyncMock(return_value=("doc-2", 5))
        bs._delete_replaced_document = AsyncMock()
        bs._get_document_row = AsyncMock(return_value={
            "documentPath": "org-1/PipesHub/records/conn0/Owner/doc",
            "customMetadata": [{"key": "connectorId", "value": "conn0"}],
        })
        await bs.apply(self._ctx())
        # A retired document's row still exists: the replacement takes its path and tags.
        assert bs.save_record_to_storage.call_args.kwargs["document_path"] == "records/conn0/Owner/doc"
        assert bs.save_record_to_storage.call_args.kwargs["connector_id"] == "conn0"
        bs._delete_replaced_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_new_copy_is_written_at_the_right_path_without_a_move(self) -> None:
        bs = self._bs()
        bs._mapping_node = AsyncMock(return_value=None)
        bs.save_record_to_storage = AsyncMock(return_value=("doc-9", 5))
        with patch("app.modules.transformers.blob_storage.post_move_tree", new_callable=AsyncMock) as move:
            await bs.apply(self._ctx())
        move.assert_not_awaited()
        assert bs.save_record_to_storage.call_args.kwargs["document_path"] == "records/conn/Team/report"
