"""Tests for BlobStorage upload_next_version, save_reconciliation_metadata,
_create_metadata_document, and get_reconciliation_metadata paths."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.transformers.blob_storage import (
    BlobStorage,
    ReconciliationMappingGoneError,
)


def _make_bs(*, config_service=None, graph_provider=None):
    bs = BlobStorage(
        logger=MagicMock(),
        config_service=config_service or AsyncMock(),
        graph_provider=graph_provider or AsyncMock(),
    )
    # No document left unmapped by an earlier attempt, unless a test says so.
    bs._find_unmapped_record_document = AsyncMock(return_value=None)
    return bs


def _configure_auth(bs, storage_type="s3"):
    bs.config_service.get_config = AsyncMock(
        side_effect=[
            {"scopedJwtSecret": "secret"},
            {"cm": {"endpoint": "http://localhost:3001"}},
            {"storageType": storage_type},
        ]
    )


def _resp(status=200, json_value=None):
    r = AsyncMock()
    r.status = status
    r.json = AsyncMock(return_value=json_value or {})
    r.read = AsyncMock(return_value=json.dumps(json_value or {}).encode())
    r.__aenter__ = AsyncMock(return_value=r)
    r.__aexit__ = AsyncMock(return_value=False)
    return r


# ---------------------------------------------------------------------------
# upload_next_version
# ---------------------------------------------------------------------------


class TestUploadNextVersionLocal:
    @pytest.mark.asyncio
    async def test_local_success(self):
        bs = _make_bs()
        _configure_auth(bs, "local")

        upload_resp = _resp(200, {"_id": "doc-new"})

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=upload_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            doc_id, size = await bs.upload_next_version(
                "org-1", "rec-1", "doc-123",
                {"data": "hello"}, "vr-1",
            )
        assert doc_id == "doc-123"
        assert size > 0

    @pytest.mark.asyncio
    async def test_local_non_200_raises(self):
        bs = _make_bs()
        _configure_auth(bs, "local")

        err_resp = _resp(500, {"error": "boom"})

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=err_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            with pytest.raises(Exception, match="Failed to upload next version"):
                await bs.upload_next_version(
                    "org-1", "rec-1", "doc-123",
                    {"data": "hello"}, "vr-1",
                )

    @pytest.mark.asyncio
    async def test_local_non_versioned_document_raises_specific_error(self):
        bs = _make_bs()
        _configure_auth(bs, "local")

        err_resp = _resp(
            400,
            {
                "error": {
                    "code": "HTTP_BAD_REQUEST",
                    "message": "This document cannot be versioned",
                }
            },
        )

        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=err_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            with pytest.raises(Exception, match="This document cannot be versioned"):
                await bs.upload_next_version(
                    "org-1", "rec-1", "doc-legacy",
                    {"data": "hello"}, "vr-1",
                )


class TestUploadNextVersionS3:
    @pytest.mark.asyncio
    async def test_s3_success(self):
        bs = _make_bs()
        _configure_auth(bs, "s3")
        bs._get_signed_url = AsyncMock(return_value={"signedUrl": "https://x/y"})
        bs._upload_to_signed_url = AsyncMock(return_value=200)

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            doc_id, size = await bs.upload_next_version(
                "org-1", "rec-1", "doc-X",
                {"r": 1}, "vr-1",
            )
        assert doc_id == "doc-X"
        assert size > 0
        bs._upload_to_signed_url.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_s3_missing_signed_url_raises(self):
        bs = _make_bs()
        _configure_auth(bs, "s3")
        bs._get_signed_url = AsyncMock(return_value={})  # no signedUrl

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            with pytest.raises(Exception, match="No signed URL"):
                await bs.upload_next_version(
                    "org-1", "rec-1", "doc-X", {"r": 1}, "vr-1",
                )

    @pytest.mark.asyncio
    async def test_compression_failure_falls_back_to_uncompressed(self):
        bs = _make_bs()
        _configure_auth(bs, "s3")
        bs._get_signed_url = AsyncMock(return_value={"signedUrl": "https://x/y"})
        bs._upload_to_signed_url = AsyncMock(return_value=200)
        bs._compress_record = MagicMock(side_effect=RuntimeError("compress boom"))

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            doc_id, size = await bs.upload_next_version(
                "org-1", "rec-1", "doc-Y", {"r": 1}, "vr-1",
            )
        assert doc_id == "doc-Y"
        assert size > 0

    @pytest.mark.asyncio
    async def test_s3_non_versioned_error_includes_phrase(self):
        bs = _make_bs()
        _configure_auth(bs, "s3")

        async def _raise_non_versioned(*args, **kwargs):
            raise Exception("Failed with status 400: This document cannot be versioned")

        bs._get_signed_url = AsyncMock(side_effect=_raise_non_versioned)

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            with pytest.raises(Exception, match="cannot be versioned"):
                await bs.upload_next_version(
                    "org-1", "rec-1", "doc-legacy", {"r": 1}, "vr-1",
                )


# ---------------------------------------------------------------------------
# save_reconciliation_metadata
# ---------------------------------------------------------------------------


class TestSaveReconciliationMetadata:
    @pytest.mark.asyncio
    async def test_no_existing_mapping_creates_new_document(self):
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value=None)
        graph_provider.batch_upsert_nodes = AsyncMock()
        bs = _make_bs(graph_provider=graph_provider)
        bs._create_metadata_document = AsyncMock(return_value="meta-new")

        result = await bs.save_reconciliation_metadata(
            "org", "rec", "vr", {"a": 1},
        )

        assert result == "meta-new"
        bs._create_metadata_document.assert_awaited_once()
        # A first mapping is created with its org, never upserted bare.
        graph_provider.batch_upsert_nodes.assert_not_awaited()
        key, collection, node = graph_provider.create_node_if_absent.await_args.args
        assert (key, collection) == ("vr", "virtualRecordToDocIdMapping")
        assert node["orgId"] == "org"
        assert (node["id"], node["virtualRecordId"], node["record_metadata_doc_id"]) == ("vr", "vr", "meta-new")

    @pytest.mark.asyncio
    async def test_a_required_mapping_that_is_gone_saves_nothing_and_creates_none(self) -> None:
        """A save before COMPLETED requires the mapping its run wrote: a record deleted meanwhile gets no mapping back."""
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value=None)
        bs = _make_bs(graph_provider=graph_provider)
        bs._create_metadata_document = AsyncMock(return_value="meta-new")
        bs._find_unmapped_record_document = AsyncMock(return_value=None)

        assert await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1}, require_mapping=True) is None

        bs._create_metadata_document.assert_not_awaited()
        bs._find_unmapped_record_document.assert_not_awaited()
        graph_provider.create_node_if_absent.assert_not_awaited()
        assert graph_provider.get_document.await_args.kwargs == {"raise_on_error": True}

    @pytest.mark.asyncio
    async def test_a_required_mapping_whose_read_fails_raises_and_saves_nothing(self) -> None:
        """An outage is not an absent mapping: the save fails, so COMPLETED is not written after it."""
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(side_effect=RuntimeError("graph down"))
        bs = _make_bs(graph_provider=graph_provider)
        bs._create_metadata_document = AsyncMock(return_value="meta-new")

        with pytest.raises(RuntimeError):
            await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1}, require_mapping=True)
        bs._create_metadata_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_required_mapping_deleted_during_the_save_is_not_brought_back(self) -> None:
        """The mapping is there at the first read and gone when the metadata id is written: no mapping is created."""
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(side_effect=[{"record_doc_id": "rec-doc"}, None])
        bs = _make_bs(graph_provider=graph_provider)
        bs._find_unmapped_record_document = AsyncMock(return_value=None)
        bs._create_metadata_document = AsyncMock(return_value="meta-new")

        bs._delete_replaced_document = AsyncMock()

        assert await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1}, require_mapping=True) is None

        graph_provider.create_node_if_absent.assert_not_awaited()
        graph_provider.batch_update_nodes.assert_not_awaited()
        # QA-CIT3b-3: nothing names what it uploaded, so it is deleted now rather than stranded.
        bs._delete_replaced_document.assert_awaited_once_with("org", "meta-new", "vr")

    @pytest.mark.asyncio
    async def test_a_required_mapping_that_exists_is_saved_as_before(self) -> None:
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"record_metadata_doc_id": "existing"})
        bs = _make_bs(graph_provider=graph_provider)
        bs._update_metadata_buffer = AsyncMock(return_value=("existing", 1))

        assert await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1}, require_mapping=True) == "existing"
        bs._update_metadata_buffer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_existing_mapping_uploads_next_version(self):
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(
            return_value={"record_metadata_doc_id": "existing"}
        )
        graph_provider.batch_upsert_nodes = AsyncMock()
        bs = _make_bs(graph_provider=graph_provider)
        bs._update_metadata_buffer = AsyncMock(return_value=("existing", 123))

        result = await bs.save_reconciliation_metadata(
            "org", "rec", "vr", {"a": 1},
        )
        assert result == "existing"
        bs._update_metadata_buffer.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_lookup_error_fails_without_creating(self) -> None:
        # Creating here left the existing metadata document unreferenced.
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(side_effect=RuntimeError("db err"))
        graph_provider.batch_upsert_nodes = AsyncMock()
        bs = _make_bs(graph_provider=graph_provider)
        bs._create_metadata_document = AsyncMock(return_value="fresh")

        with pytest.raises(RuntimeError, match="db err"):
            await bs.save_reconciliation_metadata("org", "rec", "vr", {})
        bs._create_metadata_document.assert_not_awaited()
        graph_provider.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unmapped_metadata_document_is_reused(self) -> None:
        # A worker stored the metadata, then died before recording it.
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"record_doc_id": "rec-doc"})
        graph_provider.batch_upsert_nodes = AsyncMock()
        bs = _make_bs(graph_provider=graph_provider)
        bs._find_unmapped_record_document = AsyncMock(return_value="meta-left-behind")
        bs._update_metadata_buffer = AsyncMock(return_value=("meta-left-behind", 9))
        bs._create_metadata_document = AsyncMock()

        result = await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1})

        assert result == "meta-left-behind"
        bs._find_unmapped_record_document.assert_awaited_once_with("org", "vr", kind="metadata")
        bs._create_metadata_document.assert_not_awaited()
        graph_provider.batch_upsert_nodes.assert_not_awaited()
        # The existing row named no org: the org goes in with the metadata id, in one
        # write that expects it still absent.
        key, collection, updates, expected = graph_provider.update_node_fields_if_match.await_args.args
        assert (key, collection, expected) == ("vr", "virtualRecordToDocIdMapping", {"orgId": None})
        assert (updates["record_metadata_doc_id"], updates["orgId"]) == ("meta-left-behind", "org")
        graph_provider.batch_update_nodes.assert_not_awaited()

    @staticmethod
    def _reusing(mapping: dict) -> tuple[AsyncMock, BlobStorage]:
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value=mapping)
        bs = _make_bs(graph_provider=graph_provider)
        bs._find_unmapped_record_document = AsyncMock(return_value="meta-left-behind")
        bs._update_metadata_buffer = AsyncMock(return_value=("meta-left-behind", 9))
        bs._create_metadata_document = AsyncMock()
        return graph_provider, bs

    @pytest.mark.asyncio
    async def test_a_switched_mapping_without_an_org_gets_it(self) -> None:
        # A stored write switched an old org-less row before this reconciliation ran.
        graph_provider, bs = self._reusing({"documentId": "doc-1", "switchSeq": 3})
        graph_provider.update_node_fields_if_match = AsyncMock(return_value=True)

        assert await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1}) == "meta-left-behind"

        _, _, updates, expected = graph_provider.update_node_fields_if_match.await_args.args
        assert expected == {"documentId": "doc-1", "switchSeq": 3, "orgId": None}
        assert (updates["record_metadata_doc_id"], updates["orgId"]) == ("meta-left-behind", "org")
        graph_provider.update_node_fields_if_match.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_null_org_counts_as_missing(self) -> None:
        graph_provider, bs = self._reusing({"documentId": "doc-1", "switchSeq": 3, "orgId": None})
        graph_provider.update_node_fields_if_match = AsyncMock(return_value=True)

        await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1})

        _, _, updates, expected = graph_provider.update_node_fields_if_match.await_args.args
        assert (updates["orgId"], expected["orgId"]) == ("org", None)

    @pytest.mark.asyncio
    async def test_a_mapping_that_names_its_org_is_not_touched_again(self) -> None:
        graph_provider, bs = self._reusing({"documentId": "doc-1", "switchSeq": 3, "orgId": "org"})
        graph_provider.update_node_fields_if_match = AsyncMock(return_value=True)

        await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1})

        _, _, updates, expected = graph_provider.update_node_fields_if_match.await_args.args
        assert "orgId" not in updates and "orgId" not in expected

    @pytest.mark.asyncio
    async def test_a_mapping_removed_before_the_metadata_is_named_fails_the_save(self) -> None:
        # The record's delete took the mapping between the read and the write.
        graph_provider, bs = self._reusing({"record_doc_id": "rec-doc", "orgId": "org"})
        graph_provider.batch_update_nodes = AsyncMock(return_value=False)
        bs._delete_replaced_document = AsyncMock()

        with pytest.raises(ReconciliationMappingGoneError):
            await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1})

        bs._delete_replaced_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_org_less_mapping_removed_before_the_write_fails_the_save(self) -> None:
        graph_provider, bs = self._reusing({"record_doc_id": "rec-doc"})
        graph_provider.update_node_fields_if_match = AsyncMock(return_value=False)
        graph_provider.batch_update_nodes = AsyncMock(return_value=False)

        with pytest.raises(ReconciliationMappingGoneError):
            await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1})

    @pytest.mark.asyncio
    async def test_failure_in_create_propagates(self):
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value=None)
        bs = _make_bs(graph_provider=graph_provider)
        bs._create_metadata_document = AsyncMock(side_effect=RuntimeError("boom"))

        with pytest.raises(RuntimeError, match="boom"):
            await bs.save_reconciliation_metadata("org", "rec", "vr", {})

    @pytest.mark.asyncio
    async def test_existing_non_versioned_metadata_falls_back_to_create(self):
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(
            return_value={"record_metadata_doc_id": "legacy-meta", "orgId": "org"}
        )
        graph_provider.batch_upsert_nodes = AsyncMock()
        bs = _make_bs(graph_provider=graph_provider)
        bs.upload_next_version = AsyncMock(
            side_effect=Exception("This document cannot be versioned")
        )
        bs._create_metadata_document = AsyncMock(return_value="meta-new")

        result = await bs.save_reconciliation_metadata(
            "org", "rec", "vr", {"k": "v"},
        )

        assert result == "meta-new"
        bs._create_metadata_document.assert_awaited_once()
        graph_provider.batch_upsert_nodes.assert_not_awaited()
        graph_provider.batch_update_nodes.assert_awaited_once()


# ---------------------------------------------------------------------------
# _create_metadata_document
# ---------------------------------------------------------------------------


class TestCreateMetadataDocumentLocal:
    @pytest.mark.asyncio
    async def test_local_success(self):
        bs = _make_bs()
        _configure_auth(bs, "local")

        post_resp = _resp(200, {"_id": "meta-local"})
        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=post_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            result = await bs._create_metadata_document(
                "org", "rec", "vr", {"m": 1},
            )
        assert result == "meta-local"

    @pytest.mark.asyncio
    async def test_local_non_200_raises(self):
        bs = _make_bs()
        _configure_auth(bs, "local")

        err_resp = _resp(500, {"error": "kaboom"})
        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=err_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            with pytest.raises(Exception, match="Failed to create metadata document"):
                await bs._create_metadata_document("org", "rec", "vr", {})

    @pytest.mark.asyncio
    async def test_local_missing_document_id_raises(self):
        bs = _make_bs()
        _configure_auth(bs, "local")

        post_resp = _resp(200, {})  # no _id
        mock_session = AsyncMock()
        mock_session.post = MagicMock(return_value=post_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            with pytest.raises(Exception, match="No document ID"):
                await bs._create_metadata_document("org", "rec", "vr", {})


class TestCreateMetadataDocumentS3:
    @pytest.mark.asyncio
    async def test_s3_success(self):
        bs = _make_bs()
        _configure_auth(bs, "s3")
        bs._create_placeholder = AsyncMock(return_value={"_id": "meta-s3"})
        bs._get_signed_url = AsyncMock(return_value={"signedUrl": "https://x/y"})
        bs._upload_to_signed_url = AsyncMock(return_value=200)

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            result = await bs._create_metadata_document(
                "org", "rec", "vr", {"a": 1},
            )
        assert result == "meta-s3"

    @pytest.mark.asyncio
    async def test_s3_missing_placeholder_id_raises(self):
        bs = _make_bs()
        _configure_auth(bs, "s3")
        bs._create_placeholder = AsyncMock(return_value={})  # missing _id

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            with pytest.raises(Exception, match="No document ID"):
                await bs._create_metadata_document("org", "rec", "vr", {})

    @pytest.mark.asyncio
    async def test_s3_missing_signed_url_raises(self):
        bs = _make_bs()
        _configure_auth(bs, "s3")
        bs._create_placeholder = AsyncMock(return_value={"_id": "meta"})
        bs._get_signed_url = AsyncMock(return_value={})

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            with pytest.raises(Exception, match="No signed URL"):
                await bs._create_metadata_document("org", "rec", "vr", {})

    @pytest.mark.asyncio
    async def test_s3_compression_failure_uses_uncompressed(self):
        bs = _make_bs()
        _configure_auth(bs, "s3")
        bs._create_placeholder = AsyncMock(return_value={"_id": "meta"})
        bs._get_signed_url = AsyncMock(return_value={"signedUrl": "https://x"})
        bs._upload_to_signed_url = AsyncMock(return_value=200)
        bs._compress_record = MagicMock(side_effect=RuntimeError("fail"))

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            result = await bs._create_metadata_document("org", "rec", "vr", {"a": 1})
        assert result == "meta"


# ---------------------------------------------------------------------------
# get_reconciliation_metadata
# ---------------------------------------------------------------------------


class TestGetReconciliationMetadata:
    @pytest.mark.asyncio
    async def test_no_graph_provider_returns_none(self):
        bs = BlobStorage(logger=MagicMock(), config_service=AsyncMock(), graph_provider=None)
        result = await bs.get_reconciliation_metadata("vr", "org")
        assert result is None

    @pytest.mark.asyncio
    async def test_no_mapping_returns_none(self):
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value=None)
        bs = _make_bs(graph_provider=graph_provider)
        result = await bs.get_reconciliation_metadata("vr", "org")
        assert result is None

    @pytest.mark.asyncio
    async def test_mapping_without_metadata_doc_id_returns_none(self):
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"other": "x"})
        bs = _make_bs(graph_provider=graph_provider)
        result = await bs.get_reconciliation_metadata("vr", "org")
        assert result is None

    @pytest.mark.asyncio
    async def test_lookup_error_returns_none(self):
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(side_effect=RuntimeError("boom"))
        bs = _make_bs(graph_provider=graph_provider)
        result = await bs.get_reconciliation_metadata("vr", "org")
        assert result is None

    @pytest.mark.asyncio
    async def test_download_uncompressed_record_wrapped(self):
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(
            return_value={"record_metadata_doc_id": "meta-1"}
        )
        bs = _make_bs(graph_provider=graph_provider)
        _configure_auth(bs, "s3")

        payload = {"record": {"hash_to_block_ids": {"h": ["b"]}}}
        download_resp = _resp(200, payload)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=download_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            result = await bs.get_reconciliation_metadata("vr", "org")
        assert result == payload["record"]

    @pytest.mark.asyncio
    async def test_download_failure_returns_none(self):
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(
            return_value={"record_metadata_doc_id": "meta-1"}
        )
        bs = _make_bs(graph_provider=graph_provider)
        _configure_auth(bs, "s3")

        err_resp = _resp(404, {})
        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=err_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            result = await bs.get_reconciliation_metadata("vr", "org")
        assert result is None

    @pytest.mark.asyncio
    async def test_download_with_compressed_record(self):
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(
            return_value={"record_metadata_doc_id": "meta-1"}
        )
        bs = _make_bs(graph_provider=graph_provider)
        _configure_auth(bs, "s3")

        payload = {"isCompressed": True, "record": "dummy"}
        download_resp = _resp(200, payload)

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=download_resp)
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        bs._process_downloaded_record = MagicMock(return_value={"decoded": "yes"})

        with patch(
            "app.modules.transformers.blob_storage.aiohttp.ClientSession",
            return_value=mock_session,
        ):
            result = await bs.get_reconciliation_metadata("vr", "org")
        assert result == {"decoded": "yes"}

    @pytest.mark.asyncio
    async def test_auth_failure_during_download_returns_none(self):
        """An exception in _get_auth_and_config should be caught and None returned."""
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(
            return_value={"record_metadata_doc_id": "meta-1"}
        )
        bs = _make_bs(graph_provider=graph_provider)
        bs._get_auth_and_config = AsyncMock(side_effect=RuntimeError("auth fail"))

        result = await bs.get_reconciliation_metadata("vr", "org")
        assert result is None


class TestSwitchMappingOrg:
    """A switch of an existing mapping names a missing org in the same compare-and-set."""

    @pytest.mark.asyncio
    async def test_an_org_less_mapping_gets_its_org_with_the_switch(self) -> None:
        graph_provider = AsyncMock()
        graph_provider.update_node_fields_if_match = AsyncMock(return_value=True)
        bs = _make_bs(graph_provider=graph_provider)

        assert await bs._switch_mapping(
            "org", "vr", {"documentId": "doc-1", "switchSeq": 2}, {"documentId": "doc-2", "updatedAt": 5},
        )

        _, _, updates, expected = graph_provider.update_node_fields_if_match.await_args.args
        assert updates == {"documentId": "doc-2", "updatedAt": 5, "orgId": "org"}
        assert expected == {"documentId": "doc-1", "switchSeq": 2, "orgId": None}

    @pytest.mark.asyncio
    async def test_a_mapping_that_names_its_org_switches_without_it(self) -> None:
        graph_provider = AsyncMock()
        graph_provider.update_node_fields_if_match = AsyncMock(return_value=True)
        bs = _make_bs(graph_provider=graph_provider)

        await bs._switch_mapping(
            "org", "vr", {"documentId": "doc-1", "switchSeq": 2, "orgId": "org"}, {"documentId": "doc-2"},
        )

        _, _, updates, expected = graph_provider.update_node_fields_if_match.await_args.args
        assert "orgId" not in updates and "orgId" not in expected


class _OutageGraph:
    """Mapping rows by vrid; the reads named in ``fail_reads`` fail as the providers do (None unless raise_on_error)."""

    def __init__(self, row: dict | None, *, fail_reads: set[int] | None = None) -> None:
        self.row, self.reads, self.fail_reads, self.writes = row, 0, fail_reads or set(), []

    async def get_document(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict | None:
        self.reads += 1
        if self.reads in self.fail_reads:
            if raise_on_error:
                raise RuntimeError("graph down")
            return None
        return dict(self.row) if self.row is not None else None

    async def update_node_fields_if_match(self, key, collection, updates, expected, **_: object) -> bool:
        self.writes.append("cas")
        if self.row is None or any(self.row.get(k) != v for k, v in expected.items()):
            return False
        self.row.update(updates)
        return True

    async def create_node_if_absent(self, key, collection, doc) -> bool:
        self.writes.append("create")
        if self.row is None:
            self.row = dict(doc)
            return True
        return False

    async def batch_update_nodes(self, nodes, collection) -> bool:
        self.writes.append("batch")
        if self.row is None:
            return False
        self.row.update({k: v for k, v in nodes[0].items() if k != "_key"})
        return True


class TestRequiredMappingOutages:
    """QA-CIT3b-2/3 (probes P1, P2, P3): an outage is not an absence, and a delete racing the save strands nothing."""

    @pytest.mark.asyncio
    async def test_p1_an_outage_at_the_mapping_reread_fails_the_save(self) -> None:
        g = _OutageGraph({"documentId": "rec-doc", "switchSeq": 3, "orgId": "org"}, fail_reads={2})
        bs = _make_bs(graph_provider=g)
        bs._find_unmapped_record_document = AsyncMock(return_value=None)
        bs._create_metadata_document = AsyncMock(return_value="meta-new")
        with pytest.raises(RuntimeError, match="graph down"):
            await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1}, require_mapping=True)
        assert "record_metadata_doc_id" not in g.row

    @pytest.mark.asyncio
    async def test_p2_an_outage_on_a_replacement_never_deletes_the_document_the_mapping_names(self) -> None:
        g = _OutageGraph(
            {"documentId": "rec-doc", "switchSeq": 3, "orgId": "org", "record_metadata_doc_id": "meta-old"}, fail_reads={2},
        )
        bs = _make_bs(graph_provider=g)
        bs._update_metadata_buffer = AsyncMock(side_effect=RuntimeError("storage 503"))
        bs._create_metadata_document = AsyncMock(return_value="meta-new")
        bs._delete_replaced_document = AsyncMock()
        with patch("app.modules.transformers.blob_storage.asyncio.sleep", AsyncMock()), pytest.raises(RuntimeError):
            await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1}, require_mapping=True)
        assert g.row["record_metadata_doc_id"] == "meta-old"
        assert "meta-old" not in [c.args[1] for c in bs._delete_replaced_document.await_args_list]

    @pytest.mark.asyncio
    async def test_p3_a_delete_racing_the_upload_leaves_no_document_behind(self) -> None:
        g = _OutageGraph({"documentId": "rec-doc", "switchSeq": 3, "orgId": "org"})
        bs = _make_bs(graph_provider=g)
        bs._find_unmapped_record_document = AsyncMock(return_value=None)
        bs._delete_replaced_document = AsyncMock()

        async def create(*_a: object, **_k: object) -> str:
            g.row = None  # the delete's release purges storage and drops the mapping while the upload is in flight
            return "meta-new"

        bs._create_metadata_document = AsyncMock(side_effect=create)
        assert await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1}, require_mapping=True) is None
        assert g.row is None and "create" not in g.writes
        bs._delete_replaced_document.assert_awaited_once_with("org", "meta-new", "vr")

    @pytest.mark.asyncio
    async def test_p1b_without_require_mapping_the_save_still_names_its_document(self) -> None:
        g = _OutageGraph({"documentId": "rec-doc", "switchSeq": 3, "orgId": "org"})
        bs = _make_bs(graph_provider=g)
        bs._find_unmapped_record_document = AsyncMock(return_value=None)
        bs._create_metadata_document = AsyncMock(return_value="meta-new")
        assert await bs.save_reconciliation_metadata("org", "rec", "vr", {"a": 1}) == "meta-new"
        assert g.row["record_metadata_doc_id"] == "meta-new"
