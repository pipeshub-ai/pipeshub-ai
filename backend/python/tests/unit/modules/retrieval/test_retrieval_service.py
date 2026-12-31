"""Unit tests for app.modules.retrieval.retrieval_service.RetrievalService."""

import asyncio
import contextlib
import logging
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.documents import Document
from qdrant_client import models

from app.exceptions.fastapi_responses import Status
from app.modules.retrieval.retrieval_service import (
    ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE,
    DEFAULT_SEARCH_LIMIT,
    PERMISSION_CHECK_UNAVAILABLE_MESSAGE,
    SEARCH_STORAGE_OUTAGE_MESSAGE,
    SEARCH_STORAGE_UNAVAILABLE_MESSAGE,
    QueryEmbeddingTimedOutError,
    RetrievalService,
)
from app.modules.transformers.blob_storage import StorageDocumentNotFoundError, StorageLookupUnavailableError
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.services.vector_db.search_retry import VectorSearchUnavailableError
from app.utils.chat_helpers import attach_connector_instance_names
from tests.support.log_capture import assert_text_free, failure_line
from tests.support.provider_errors import SENTINELS, httpx_error, openai_error

# ---------------------------------------------------------------------------
# Helpers to build a RetrievalService without real FastEmbedSparse / model load
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _record_apps() -> None:
    """The apps of the records these searches read, as the store holds them: the link rule reads each record's app."""
    from app.models.entities import remember_app_types

    remember_app_types({f"app-{n.lower().replace(' ', '-')}": t for n, t in {
        "DRIVE": "Drive", "GMAIL WORKSPACE": "Gmail Workspace", "GMAIL": "Gmail", "POSTGRESQL": "PostgreSQL", "S3": "S3",
    }.items()})



@pytest.fixture(autouse=True)
def _clear_user_cache():
    """Clear module-level user cache before each test to prevent cross-test pollution."""
    import app.modules.retrieval.retrieval_service as mod
    mod._user_cache.clear()
    yield
    mod._user_cache.clear()


@pytest.fixture(autouse=True)
def _a_user_with_a_graph_key(mock_graph_provider) -> None:
    """The shared provider's default user has no key, and no hit is checked without one."""
    mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "test@example.com"}


@pytest.fixture
def _patch_sparse():
    """Patch SparseEmbedder so no model is loaded."""
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder") as mock_cls:
        sparse_instance = AsyncMock()
        sparse_instance.embed_query = AsyncMock(return_value=MagicMock(indices=[0], values=[1.0]))
        mock_cls.return_value = sparse_instance
        yield sparse_instance


def _make_collection_registry(collection_name="test_collection"):
    """Mock CollectionRegistry that always resolves to ``collection_name``."""
    registry = MagicMock()
    registry.strategy_name = "single"
    registry.resolve_for_query = AsyncMock(return_value=[collection_name])
    return registry


@pytest.fixture
def retrieval_service(
    logger, mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store, _patch_sparse
):
    from app.modules.retrieval.retrieval_service import RetrievalService

    svc = RetrievalService(
        logger=logger,
        config_service=mock_config_service,
        collection_registry=_make_collection_registry(),
        vector_db_service=mock_vector_db_service,
        graph_provider=mock_graph_provider,
        blob_store=mock_blob_store,
    )
    return svc


# ============================================================================
# _format_results
# ============================================================================

def _admits(records_by_vrid: dict[str, str]) -> AsyncMock:
    """check_access as the search verifier asks it: by virtual record id."""
    return AsyncMock(side_effect=lambda _user_key, _org_id, *, node_ids=(), virtual_record_ids=(), **_kwargs: AccessCheck(
        node_ids=frozenset(node_ids), node_ids_in_scope=frozenset(node_ids),
        records_by_vrid={v: records_by_vrid[v] for v in virtual_record_ids if v in records_by_vrid},
    ))


class TestFormatResults:
    def test_formats_document_score_pairs(self, retrieval_service):
        doc = Document(page_content="hello world", metadata={"orgId": "org1"})
        results = retrieval_service._format_results([(doc, 0.95)])
        assert len(results) == 1
        assert results[0]["score"] == 0.95
        assert results[0]["content"] == "hello world"
        assert results[0]["citationType"] == "vectordb|document"
        assert results[0]["metadata"]["orgId"] == "org1"

    def test_formats_multiple_results(self, retrieval_service):
        pairs = [
            (Document(page_content=f"doc{i}", metadata={"id": str(i)}), float(i) / 10)
            for i in range(3)
        ]
        results = retrieval_service._format_results(pairs)
        assert len(results) == 3
        assert results[2]["score"] == pytest.approx(0.2)

    def test_formats_empty_list(self, retrieval_service):
        assert retrieval_service._format_results([]) == []


# ============================================================================
# _create_empty_response
# ============================================================================

class TestCreateEmptyResponse:
    def test_does_not_expose_accessible_record_map(self, retrieval_service):
        resp = retrieval_service._create_empty_response("no access", Status.ACCESSIBLE_RECORDS_NOT_FOUND)
        assert "accessible_virtual_id_to_record_id" not in resp

    def test_success_status(self, retrieval_service):
        resp = retrieval_service._create_empty_response("ok", Status.SUCCESS)
        assert resp["status"] == "success"
        assert resp["status_code"] == 200
        assert resp["searchResults"] == []
        assert resp["records"] == []
        assert resp["message"] == "ok"

    def test_error_status(self, retrieval_service):
        resp = retrieval_service._create_empty_response("err", Status.ERROR)
        assert resp["status_code"] == 500

    def test_accessible_records_not_found(self, retrieval_service):
        resp = retrieval_service._create_empty_response("no access", Status.ACCESSIBLE_RECORDS_NOT_FOUND)
        assert resp["status_code"] == 404

    def test_vector_db_empty(self, retrieval_service):
        resp = retrieval_service._create_empty_response("empty", Status.VECTOR_DB_EMPTY)
        assert resp["status_code"] == 503

    def test_vector_db_not_ready(self, retrieval_service):
        resp = retrieval_service._create_empty_response("not ready", Status.VECTOR_DB_NOT_READY)
        assert resp["status_code"] == 503

    def test_empty_response_status(self, retrieval_service):
        resp = retrieval_service._create_empty_response("nothing", Status.EMPTY_RESPONSE)
        assert resp["status_code"] == 200


# ============================================================================
# _create_virtual_to_record_mapping
# ============================================================================

class TestCreateVirtualToRecordMapping:
    def test_maps_virtual_ids_to_first_record(self, retrieval_service):
        records = [
            {"virtualRecordId": "vr1", "_key": "rec1", "name": "first"},
            {"virtualRecordId": "vr1", "_key": "rec2", "name": "second"},
            {"virtualRecordId": "vr2", "_key": "rec3", "name": "third"},
        ]
        mapping = retrieval_service._create_virtual_to_record_mapping(records, ["vr1", "vr2"])
        assert mapping["vr1"]["_key"] == "rec1"
        assert mapping["vr2"]["_key"] == "rec3"

    def test_only_maps_requested_virtual_ids(self, retrieval_service):
        records = [
            {"virtualRecordId": "vr1", "_key": "rec1"},
            {"virtualRecordId": "vr2", "_key": "rec2"},
        ]
        mapping = retrieval_service._create_virtual_to_record_mapping(records, ["vr1"])
        assert "vr1" in mapping
        assert "vr2" not in mapping

    def test_skips_none_virtual_record_id(self, retrieval_service):
        records = [{"virtualRecordId": None, "_key": "rec1"}]
        mapping = retrieval_service._create_virtual_to_record_mapping(records, [None])
        assert len(mapping) == 0

    def test_skips_none_key(self, retrieval_service):
        records = [{"virtualRecordId": "vr1", "_key": None}]
        mapping = retrieval_service._create_virtual_to_record_mapping(records, ["vr1"])
        assert len(mapping) == 0

    def test_handles_empty_records(self, retrieval_service):
        mapping = retrieval_service._create_virtual_to_record_mapping([], ["vr1"])
        assert mapping == {}

    def test_handles_empty_virtual_ids(self, retrieval_service):
        records = [{"virtualRecordId": "vr1", "_key": "rec1"}]
        mapping = retrieval_service._create_virtual_to_record_mapping(records, [])
        assert mapping == {}

    def test_skips_non_dict_records(self, retrieval_service):
        records = [None, "invalid", {"virtualRecordId": "vr1", "_key": "rec1"}]
        mapping = retrieval_service._create_virtual_to_record_mapping(records, ["vr1"])
        assert "vr1" in mapping

    def test_virtual_id_not_in_records_omitted(self, retrieval_service):
        records = [{"virtualRecordId": "vr1", "_key": "rec1"}]
        mapping = retrieval_service._create_virtual_to_record_mapping(records, ["vr999"])
        assert "vr999" not in mapping


class TestAttachConnectorInstanceNames:
    @pytest.mark.asyncio
    async def test_labels_records_with_their_connector_instance_name(self, retrieval_service, mock_graph_provider) -> None:
        apps = {
            "c-mkt": {"_key": "c-mkt", "name": "Marketing Drive", "type": "Drive"},
            "c-eng": {"_key": "c-eng", "name": "Eng SharePoint", "type": "SharePoint Online"},
        }
        mock_graph_provider.get_document = AsyncMock(side_effect=lambda key, _c: apps.get(key))
        records = [
            {"_key": "r1", "connectorName": "DRIVE", "connectorId": "c-mkt"},
            {"_key": "r2", "connectorName": "SHAREPOINT ONLINE", "connectorId": "c-eng"},
            {"_key": "r3", "connectorName": "DRIVE", "connectorId": "c-mkt"},
        ]

        await attach_connector_instance_names(mock_graph_provider, records, None)

        assert [r["connectorInstanceName"] for r in records] == ["Marketing Drive", "Eng SharePoint", "Marketing Drive"]
        # One lookup per connector, not per record, and only in the apps collection.
        assert sorted(c.args for c in mock_graph_provider.get_document.await_args_list) == [
            ("c-eng", "apps"), ("c-mkt", "apps"),
        ]

    @pytest.mark.asyncio
    async def test_unresolvable_connector_leaves_record_unlabelled(self, retrieval_service, mock_graph_provider) -> None:
        async def get_document(key: str, _collection: str) -> None:
            # c-gone: the instance no longer exists; anything else: the lookup fails.
            if key != "c-gone":
                raise RuntimeError("graph down")

        mock_graph_provider.get_document = AsyncMock(side_effect=get_document)
        records = [
            {"_key": "r1", "connectorId": "c-gone"},
            {"_key": "r2", "connectorId": "c-err"},
            {"_key": "r3"},
            None,
        ]

        await attach_connector_instance_names(mock_graph_provider, records, None)

        for r in records[:3]:
            assert "connectorInstanceName" not in r

    @pytest.mark.asyncio
    async def test_slow_lookup_is_abandoned_not_awaited(self, retrieval_service, mock_graph_provider) -> None:
        async def never_returns(_key: str, _collection: str) -> None:
            await asyncio.Event().wait()

        mock_graph_provider.get_document = AsyncMock(side_effect=never_returns)
        records = [{"_key": "r1", "connectorId": "c-slow"}]

        with patch("app.utils.chat_helpers.CONNECTOR_NAME_LOOKUP_TIMEOUT_SECONDS", 0.05):
            await asyncio.wait_for(attach_connector_instance_names(mock_graph_provider, records, None), timeout=2)

        assert "connectorInstanceName" not in records[0]

    @pytest.mark.asyncio
    async def test_a_slow_app_does_not_cost_a_fast_one_its_name(self, retrieval_service, mock_graph_provider) -> None:
        async def lookup(key: str, _collection: str) -> dict | None:
            if key == "c-slow":
                await asyncio.Event().wait()
            return {"name": "Contracts"}

        mock_graph_provider.get_document = AsyncMock(side_effect=lookup)
        records = [{"_key": "r1", "connectorId": "c-slow"}, {"_key": "r2", "connectorId": "c-fast"}]

        with patch("app.utils.chat_helpers.CONNECTOR_NAME_LOOKUP_TIMEOUT_SECONDS", 0.05):
            await attach_connector_instance_names(mock_graph_provider, records, None)

        assert "connectorInstanceName" not in records[0]
        assert records[1]["connectorInstanceName"] == "Contracts"


# ============================================================================
# to_qdrant_sparse (static method)
# ============================================================================

class TestToQdrantSparse:
    def test_passthrough_sparse_vector(self, retrieval_service):
        from app.modules.retrieval.retrieval_service import RetrievalService
        sv = models.SparseVector(indices=[1, 2], values=[0.5, 0.6])
        result = RetrievalService.to_qdrant_sparse(sv)
        assert result is sv

    def test_converts_object_with_attributes(self, retrieval_service):
        from app.modules.retrieval.retrieval_service import RetrievalService
        obj = MagicMock()
        obj.indices = [1, 2, 3]
        obj.values = [0.1, 0.2, 0.3]
        # Ensure isinstance check fails so we go to hasattr path
        result = RetrievalService.to_qdrant_sparse(obj)
        assert isinstance(result, models.SparseVector)
        assert list(result.indices) == [1, 2, 3]
        assert list(result.values) == [0.1, 0.2, 0.3]

    def test_converts_dict(self, retrieval_service):
        from app.modules.retrieval.retrieval_service import RetrievalService
        d = {"indices": [10, 20], "values": [0.5, 0.8]}
        result = RetrievalService.to_qdrant_sparse(d)
        assert isinstance(result, models.SparseVector)
        assert list(result.indices) == [10, 20]

    def test_raises_on_invalid_input(self, retrieval_service):
        from app.modules.retrieval.retrieval_service import RetrievalService
        with pytest.raises(ValueError, match="Cannot convert"):
            RetrievalService.to_qdrant_sparse("invalid")


# ============================================================================
# get_embedding_model_name
# ============================================================================

class TestGetEmbeddingModelName:
    def test_from_model_name_attr(self, retrieval_service):
        emb = MagicMock(spec=["model_name"])
        emb.model_name = "bge-base"
        assert retrieval_service.get_embedding_model_name(emb) == "bge-base"

    def test_from_model_attr(self, retrieval_service):
        emb = MagicMock(spec=["model"])
        emb.model = "text-embed"
        assert retrieval_service.get_embedding_model_name(emb) == "text-embed"

    def test_from_model_id_attr(self, retrieval_service) -> None:
        # Bedrock's embeddings name their model in ``model_id`` only.
        emb = MagicMock(spec=["model_id"])
        emb.model_id = "amazon.titan-embed-text-v2:0"
        assert retrieval_service.get_embedding_model_name(emb) == "amazon.titan-embed-text-v2:0"

    def test_returns_none_no_attr(self, retrieval_service):
        emb = MagicMock(spec=[])
        assert retrieval_service.get_embedding_model_name(emb) is None


# ============================================================================
# _get_user_cached
# ============================================================================

# ============================================================================
# get_llm_instance
# ============================================================================

class TestGetLlmInstance:
    @pytest.mark.asyncio
    async def test_returns_default_llm(self, retrieval_service, mock_config_service):
        with patch("app.utils.llm.get_generator_model") as mock_gen:
            mock_gen.return_value = MagicMock()
            result = await retrieval_service.get_llm_instance()
            assert result is not None

    @pytest.mark.asyncio
    async def test_fallback_to_first_provider(self, retrieval_service, mock_config_service):
        mock_config_service.get_config.return_value = {
            "llm": [
                {"provider": "openai", "isDefault": False, "configuration": {"model": "gpt-4"}},
            ]
        }
        with patch("app.utils.llm.get_generator_model") as mock_gen:
            mock_gen.return_value = MagicMock()
            result = await retrieval_service.get_llm_instance()
            assert result is not None

    @pytest.mark.asyncio
    async def test_returns_none_on_error(self, retrieval_service, mock_config_service):
        mock_config_service.get_config.side_effect = Exception("config error")
        result = await retrieval_service.get_llm_instance()
        assert result is None

    @pytest.mark.asyncio
    async def test_no_supported_provider_returns_none(self, retrieval_service, mock_config_service):
        mock_config_service.get_config.return_value = {"llm": []}
        with patch("app.utils.llm.get_generator_model", return_value=None):
            result = await retrieval_service.get_llm_instance()
            assert result is None

    @pytest.mark.asyncio
    async def test_no_model_config_yet_is_not_an_error(self, retrieval_service, mock_config_service) -> None:
        """Before onboarding there is no AI-models config at all; that was logged
        as "Error getting LLM: 'NoneType' object is not subscriptable"."""
        mock_config_service.get_config.return_value = None
        with patch.object(retrieval_service, "logger", MagicMock()) as logger:
            assert await retrieval_service.get_llm_instance() is None
        logger.error.assert_not_called()


# ============================================================================
# get_embedding_model_instance
# ============================================================================

class TestGetEmbeddingModelInstance:
    @pytest.mark.asyncio
    async def test_uses_default_when_no_embedding_config(self, retrieval_service, mock_config_service):
        """With no embedding config present, falls back to the built-in default model."""
        mock_config_service.get_config.return_value = {"embedding": []}
        with patch("app.utils.llm.get_default_embedding_model") as mock_def:
            mock_def.return_value = MagicMock()
            result = await retrieval_service.get_embedding_model_instance()
            assert result is not None
            mock_def.assert_called_once()

    @pytest.mark.asyncio
    async def test_caches_model_when_config_unchanged(self, retrieval_service, mock_config_service):
        """The model is cached and reused when the embedding config hasn't changed."""
        mock_config_service.get_config.return_value = {
            "embedding": [
                {"provider": "openai", "isDefault": True,
                 "configuration": {"model": "text-embedding-3-small"}}
            ]
        }
        with patch("app.utils.llm.get_embedding_model") as mock_emb:
            mock_emb.return_value = MagicMock()
            first = await retrieval_service.get_embedding_model_instance()
            second = await retrieval_service.get_embedding_model_instance()
            # Cached: config read twice (to check for changes), model built once.
            assert mock_emb.call_count == 1
            assert first is second
        assert mock_config_service.get_config.await_count >= 2

    @pytest.mark.asyncio
    async def test_rebuilds_model_when_config_changes(self, retrieval_service, mock_config_service):
        """The cached model is invalidated when the embedding config changes."""
        mock_config_service.get_config.return_value = {
            "embedding": [
                {"provider": "openai", "isDefault": True,
                 "configuration": {"model": "text-embedding-3-small"}}
            ]
        }
        with patch("app.utils.llm.get_embedding_model") as mock_emb:
            model_a = MagicMock()
            model_b = MagicMock()
            mock_emb.side_effect = [model_a, model_b]
            first = await retrieval_service.get_embedding_model_instance()
            # Change the config
            mock_config_service.get_config.return_value = {
                "embedding": [
                    {"provider": "cohere", "isDefault": True,
                     "configuration": {"model": "embed-english-v3.0"}}
                ]
            }
            second = await retrieval_service.get_embedding_model_instance()
            assert mock_emb.call_count == 2
            assert first is model_a
            assert second is model_b

    @pytest.mark.asyncio
    async def test_prefers_is_default_config(self, retrieval_service, mock_config_service):
        """When multiple embedding configs exist, the isDefault one is selected
        (matching the indexing pipeline), regardless of ordering."""
        mock_config_service.get_config.return_value = {
            "embedding": [
                {"provider": "openai", "isDefault": False,
                 "configuration": {"model": "first-model"}},
                {"provider": "cohere", "isDefault": True,
                 "configuration": {"model": "default-model"}},
            ]
        }
        with patch("app.utils.llm.get_embedding_model") as mock_emb:
            mock_emb.return_value = MagicMock()
            await retrieval_service.get_embedding_model_instance()
            provider_arg = mock_emb.call_args[0][0]
            selected_cfg = mock_emb.call_args[0][1]
            assert provider_arg == "cohere"
            assert selected_cfg["configuration"]["model"] == "default-model"

    @pytest.mark.asyncio
    async def test_returns_none_on_error(self, retrieval_service, mock_config_service):
        mock_config_service.get_config.side_effect = Exception("error")
        result = await retrieval_service.get_embedding_model_instance()
        assert result is None

    @pytest.mark.asyncio
    async def test_custom_embedding_model(self, retrieval_service, mock_config_service):
        mock_config_service.get_config.return_value = {
            "embedding": [
                {"provider": "openai", "isDefault": True,
                 "configuration": {"model": "custom-embed-model"}}
            ]
        }
        with patch("app.utils.llm.get_embedding_model") as mock_emb:
            mock_emb.return_value = MagicMock()
            result = await retrieval_service.get_embedding_model_instance()
            assert result is not None


class TestQueryEmbeddingAttemptBound:
    """A stalled request to a hosted embedding API is retried well inside a search's budget."""

    @pytest.mark.asyncio
    async def test_a_hosted_model_and_a_local_one_are_told_apart(
        self, retrieval_service, mock_config_service
    ) -> None:
        mock_config_service.get_config.return_value = {
            "embedding": [{"provider": "azureOpenAI", "isDefault": True,
                           "configuration": {"model": "text-embedding-3-small"}}]
        }
        with patch("app.utils.llm.get_embedding_model", return_value=MagicMock()):
            await retrieval_service.get_embedding_model_instance()
        assert retrieval_service._cached_embedding_is_local is False

        mock_config_service.get_config.return_value = {"embedding": []}
        with patch("app.utils.llm.get_default_embedding_model",
                   return_value=MagicMock()):
            await retrieval_service.get_embedding_model_instance()
        assert retrieval_service._cached_embedding_is_local is True

    @staticmethod
    def _stalls_once() -> AsyncMock:
        calls = {"n": 0}

        async def embed(_query: str) -> list[float]:
            calls["n"] += 1
            if calls["n"] == 1:
                await asyncio.Event().wait()
            return [0.1]

        dense = AsyncMock()
        dense.aembed_query = AsyncMock(side_effect=embed)
        return dense

    @pytest.mark.asyncio
    async def test_a_stalled_attempt_with_a_hosted_model_is_retried(
        self, retrieval_service, mock_vector_db_service
    ) -> None:
        dense = self._stalls_once()
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service._cached_embedding_is_local = False
        mock_vector_db_service.query_nearest_points.return_value = [[]]

        with patch("app.modules.retrieval.retrieval_service.QUERY_EMBEDDING_ATTEMPT_TIMEOUT_SECONDS", 0.05), \
                patch("app.utils.embedding_retry.retry_delay_seconds", return_value=0):
            await asyncio.wait_for(
                retrieval_service._execute_parallel_searches(["q"], models.Filter(must=[]), 10, "org-1"),
                timeout=5,
            )

        assert dense.aembed_query.await_count == 2
        mock_vector_db_service.query_nearest_points.assert_awaited()

    @pytest.mark.asyncio
    async def test_a_local_model_is_given_the_time_it_needs(
        self, retrieval_service, mock_vector_db_service
    ) -> None:
        """A local model may still be loading (first use, or after an idle unload), so it gets far longer
        than a hosted API."""
        async def slow(_query: str) -> list[float]:
            await asyncio.sleep(0.2)
            return [0.1]

        dense = AsyncMock()
        dense.aembed_query = AsyncMock(side_effect=slow)
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        mock_vector_db_service.query_nearest_points.return_value = [[]]

        with patch("app.modules.retrieval.retrieval_service.QUERY_EMBEDDING_ATTEMPT_TIMEOUT_SECONDS", 0.05):
            await retrieval_service._execute_parallel_searches(["q"], models.Filter(must=[]), 10, "org-1")

        assert dense.aembed_query.await_count == 1

    @pytest.mark.asyncio
    async def test_a_stalled_local_model_gives_up_at_the_deadline(
        self, retrieval_service, mock_vector_db_service
    ) -> None:
        """A local embedding server that accepts the connection and never answers must not hold the search
        for the client's own timeout (600 s per attempt, retried): the search fails at the deadline."""
        async def never(_query: str) -> list[float]:
            await asyncio.Event().wait()
            return [0.1]

        dense = AsyncMock()
        dense.aembed_query = AsyncMock(side_effect=never)
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        mock_vector_db_service.query_nearest_points.return_value = [[]]

        async def search_fails_at_the_deadline() -> None:
            with pytest.raises(QueryEmbeddingTimedOutError) as failed:
                await retrieval_service._execute_parallel_searches(["q"], models.Filter(must=[]), 10, "org-1")
            assert isinstance(failed.value.__cause__, TimeoutError)

        with patch("app.modules.retrieval.retrieval_service.LOCAL_QUERY_EMBEDDING_DEADLINE_SECONDS", 0.05):
            # Outside pytest.raises: if the deadline were gone, this watchdog's own TimeoutError fails the test.
            await asyncio.wait_for(search_fails_at_the_deadline(), timeout=5)

        assert dense.aembed_query.await_count == 1

    @pytest.mark.asyncio
    async def test_a_transient_local_error_is_retried_within_the_deadline(
        self, retrieval_service, mock_vector_db_service
    ) -> None:
        """Some local clients (an OpenAI-compatible server on an internal address) don't retry themselves."""
        calls = {"n": 0}

        async def flaky(_query: str) -> list[float]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("transient")
            return [0.1]

        dense = AsyncMock()
        dense.aembed_query = AsyncMock(side_effect=flaky)
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        mock_vector_db_service.query_nearest_points.return_value = [[]]

        with patch("app.utils.embedding_retry.retry_delay_seconds", return_value=0):
            await asyncio.wait_for(
                retrieval_service._execute_parallel_searches(["q"], models.Filter(must=[]), 10, "org-1"),
                timeout=5,
            )

        assert dense.aembed_query.await_count == 2


# ============================================================================
# get_current_embedding_model_name
# ============================================================================

class TestGetCurrentEmbeddingModelName:
    @pytest.mark.asyncio
    async def test_returns_model_from_config(self, retrieval_service, mock_config_service):
        mock_config_service.get_config.return_value = {
            "embedding": [
                {"configuration": {"model": "text-embedding-3-small"}}
            ]
        }
        result = await retrieval_service.get_current_embedding_model_name()
        assert result == "text-embedding-3-small"

    @pytest.mark.asyncio
    async def test_returns_the_default_model_not_the_first(self, retrieval_service, mock_config_service) -> None:
        """The embedding guard compares against this name, so it has to be the
        model that embeds: the default one."""
        mock_config_service.get_config.return_value = {
            "embedding": [
                {"configuration": {"model": "text-embedding-3-small"}},
                {"configuration": {"model": "BAAI/bge-small-en-v1.5"}, "isDefault": True},
            ]
        }
        result = await retrieval_service.get_current_embedding_model_name()
        assert result == "BAAI/bge-small-en-v1.5"

    @pytest.mark.asyncio
    async def test_returns_default_when_no_config(self, retrieval_service, mock_config_service):
        mock_config_service.get_config.return_value = {"embedding": []}
        from app.config.constants.ai_models import DEFAULT_EMBEDDING_MODEL
        result = await retrieval_service.get_current_embedding_model_name()
        assert result == DEFAULT_EMBEDDING_MODEL

    @pytest.mark.asyncio
    async def test_returns_default_on_error(self, retrieval_service, mock_config_service):
        mock_config_service.get_config.side_effect = Exception("error")
        from app.config.constants.ai_models import DEFAULT_EMBEDDING_MODEL
        result = await retrieval_service.get_current_embedding_model_name()
        assert result == DEFAULT_EMBEDDING_MODEL

    @pytest.mark.asyncio
    async def test_returns_default_when_no_model_key(self, retrieval_service, mock_config_service):
        mock_config_service.get_config.return_value = {
            "embedding": [{"configuration": {}}]  # no "model" key
        }
        from app.config.constants.ai_models import DEFAULT_EMBEDDING_MODEL
        result = await retrieval_service.get_current_embedding_model_name()
        assert result == DEFAULT_EMBEDDING_MODEL


# ============================================================================
# _execute_parallel_searches
# ============================================================================

class TestExecuteParallelSearches:
    @pytest.mark.asyncio
    async def test_raises_without_dense_embeddings(self, retrieval_service):
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=None)
        with pytest.raises(ValueError, match="No dense embeddings"):
            await retrieval_service._execute_parallel_searches(["q"], MagicMock(), 10, "org-1")

    @pytest.mark.asyncio
    async def test_skips_sparse_when_provider_does_not_support_it(self, retrieval_service):
        """With supports_sparse_vectors=False (mock default), sparse leg is skipped gracefully."""
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1, 0.2])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service.vector_db_service.query_nearest_points = AsyncMock(return_value=[[]])
        # No sparse_embeddings, capabilities say no sparse: should NOT raise
        results = await retrieval_service._execute_parallel_searches(["q"], MagicMock(), 10, "org-1")
        assert results == []

    @pytest.mark.asyncio
    async def test_returns_formatted_results(self, retrieval_service, mock_vector_db_service):
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1, 0.2, 0.3])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)

        point = MagicMock()
        point.id = "p1"
        point.payload = {"page_content": "hello", "metadata": {"orgId": "o1"}}
        point.score = 0.95
        # New API: query_nearest_points returns list-of-lists (each inner list is one batch)
        mock_vector_db_service.query_nearest_points.return_value = [[point]]

        qdrant_filter = models.Filter(must=[])
        results = await retrieval_service._execute_parallel_searches(
            ["test query"], qdrant_filter, 10, "org-1"
        )
        assert len(results) == 1
        assert results[0]["score"] == 0.95
        assert results[0]["content"] == "hello"

    @pytest.mark.asyncio
    async def test_deduplicates_points(self, retrieval_service, mock_vector_db_service):
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)

        point = MagicMock()
        point.id = "same_id"
        point.payload = {"page_content": "text", "metadata": {}}
        point.score = 0.9
        # Two batches returning the same point — deduplication should collapse to 1
        mock_vector_db_service.query_nearest_points.return_value = [[point], [point]]

        qdrant_filter = models.Filter(must=[])
        results = await retrieval_service._execute_parallel_searches(
            ["query"], qdrant_filter, 10, "org-1"
        )
        assert len(results) == 1  # deduplicated

    @pytest.mark.asyncio
    async def test_same_block_under_two_point_ids_is_collapsed(
        self, retrieval_service, mock_vector_db_service
    ) -> None:
        """Point ids are freshly minted uuid4s per write, so the same block
        indexed under two connectors carries two of them -- see
        `result_merging.result_identity`. Deduplicating the cross-query pass on
        the raw id let one block occupy several of the caller's slots and
        several citations in the answer.
        """
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)

        def _point(point_id: str, score: float) -> MagicMock:
            point = MagicMock()
            point.id = point_id
            point.payload = {
                "page_content": "the same paragraph",
                "metadata": {"virtualRecordId": "vr-1", "blockId": "b-7"},
            }
            point.score = score
            return point

        # One batch per expanded query; the same block, written twice.
        mock_vector_db_service.query_nearest_points.return_value = [
            [_point("uuid-written-under-drive", 0.91)],
            [_point("uuid-written-under-slack", 0.88)],
        ]

        results = await retrieval_service._execute_parallel_searches(
            ["query one", "query two"], models.Filter(must=[]), 10, "org-1"
        )

        assert len(results) == 1
        assert results[0]["content"] == "the same paragraph"

    @pytest.mark.asyncio
    async def test_two_sentences_of_one_block_both_survive_expansion(
        self, retrieval_service, mock_vector_db_service
    ) -> None:
        """One block yields many vectors, all sharing its blockId.

        `vectorstore._build_text_documents` embeds a whole-block document plus
        one per sentence. When query expansion sends two queries and each
        matches a different sentence of the same paragraph, both are real hits;
        keying the cross-query dedup on the block alone would silently drop the
        second and cost recall on the default single-collection strategy.
        """
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)

        def _sentence(point_id: str, text: str) -> MagicMock:
            point = MagicMock()
            point.id = point_id
            point.payload = {
                "page_content": text,
                # Same block: one paragraph, embedded sentence by sentence.
                "metadata": {"virtualRecordId": "vr-1", "blockId": "blk-1"},
            }
            point.score = 0.9
            return point

        mock_vector_db_service.query_nearest_points.return_value = [
            [_sentence("p1", "Revenue grew 12% in Q3.")],
            [_sentence("p2", "Headcount fell over the same period.")],
        ]

        results = await retrieval_service._execute_parallel_searches(
            ["revenue", "headcount"], models.Filter(must=[]), 10, "org-1"
        )

        assert len(results) == 2
        assert {r["content"] for r in results} == {
            "Revenue grew 12% in Q3.",
            "Headcount fell over the same period.",
        }

    @pytest.mark.asyncio
    async def test_distinct_blocks_of_one_record_are_both_kept(
        self, retrieval_service, mock_vector_db_service
    ) -> None:
        """Identity is (virtualRecordId, blockId): collapsing on the record
        alone would keep one chunk per document and gut recall."""
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)

        def _point(point_id: str, block_id: str) -> MagicMock:
            point = MagicMock()
            point.id = point_id
            point.payload = {
                "page_content": f"chunk {block_id}",
                "metadata": {"virtualRecordId": "vr-1", "blockId": block_id},
            }
            point.score = 0.9
            return point

        mock_vector_db_service.query_nearest_points.return_value = [
            [_point("p1", "b-1"), _point("p2", "b-2")]
        ]

        results = await retrieval_service._execute_parallel_searches(
            ["query"], models.Filter(must=[]), 10, "org-1"
        )

        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_fans_out_and_merges_across_multiple_collections(
        self, retrieval_service, mock_vector_db_service
    ):
        """A strategy resolving 2+ collections queries each and merges results,
        deduping by point id across collections."""
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service.collection_registry.resolve_for_query = AsyncMock(
            return_value=["google_drive_records", "slack_records"]
        )

        def _point(pid, content):
            p = MagicMock()
            p.id = pid
            p.payload = {"page_content": content, "metadata": {}}
            p.score = 0.8
            return p

        async def _query_nearest_points(collection_name, requests):
            if collection_name == "google_drive_records":
                return [[_point("drive-1", "from drive")]]
            return [[_point("slack-1", "from slack")]]

        mock_vector_db_service.query_nearest_points = AsyncMock(
            side_effect=_query_nearest_points
        )

        qdrant_filter = models.Filter(must=[])
        results = await retrieval_service._execute_parallel_searches(
            ["query"], qdrant_filter, 10, "org-1"
        )

        assert mock_vector_db_service.query_nearest_points.await_count == 2
        called_collections = {
            call.kwargs["collection_name"]
            for call in mock_vector_db_service.query_nearest_points.await_args_list
        }
        assert called_collections == {"google_drive_records", "slack_records"}
        contents = {r["content"] for r in results}
        assert contents == {"from drive", "from slack"}

    @pytest.mark.asyncio
    async def test_one_failing_collection_degrades_instead_of_failing(
        self, retrieval_service, mock_vector_db_service
    ):
        """A search over N collections must not error because one is down."""
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service.collection_registry.resolve_for_query = AsyncMock(
            return_value=["good_records", "broken_records"]
        )

        point = MagicMock()
        point.id = "p1"
        point.payload = {"page_content": "survived", "metadata": {}}
        point.score = 0.7

        async def _query_nearest_points(collection_name, requests):
            if collection_name == "broken_records":
                raise RuntimeError("index closed")
            return [[point]]

        mock_vector_db_service.query_nearest_points = AsyncMock(
            side_effect=_query_nearest_points
        )

        results = await retrieval_service._execute_parallel_searches(
            ["query"], models.Filter(must=[]), 10, "org-1"
        )

        assert [r["content"] for r in results] == ["survived"]

    @pytest.mark.asyncio
    async def test_same_block_in_two_collections_collapses_to_its_best_rank(
        self, retrieval_service, mock_vector_db_service
    ):
        """The dedup matrix lets one VRID be indexed into several collections.

        Identity is the *block*, not the document: point ids are fresh uuid4s
        per write, so the same block indexed into two collections yields two
        ids the caller's point-id dedup cannot catch.

        Which copy survives is decided by rank, not by score — the providers
        return rank-fused scores, so the numbers are not comparable across
        collections (see result_merging).
        """
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service.collection_registry.resolve_for_query = AsyncMock(
            return_value=["a_records", "b_records"]
        )

        def _point(pid, score, block_id="blk-1"):
            p = MagicMock()
            p.id = pid
            p.payload = {
                # The same block in two collections carries the same text --
                # that is what makes it the same block. The copies are told
                # apart by point_id below, not by their content.
                "page_content": f"text of {block_id}",
                "metadata": {"virtualRecordId": "vr-shared", "blockId": block_id},
            }
            p.score = score
            return p

        async def _query_nearest_points(collection_name, requests):
            if collection_name == "a_records":
                # Rank 2 here — a filler block occupies rank 1.
                return [[_point("filler", 0.4, block_id="blk-filler"), _point("worse-rank", 0.3)]]
            # Rank 1 in its own collection.
            return [[_point("better-rank", 0.9)]]

        mock_vector_db_service.query_nearest_points = AsyncMock(
            side_effect=_query_nearest_points
        )

        results = await retrieval_service._execute_parallel_searches(
            ["query"], models.Filter(must=[]), 10, "org-1"
        )

        surviving_point_ids = [r["metadata"]["point_id"] for r in results]
        # One copy of the shared block, and it is the better-ranked one.
        assert "worse-rank" not in surviving_point_ids
        assert "better-rank" in surviving_point_ids
        assert len(results) == 2  # the shared block plus the filler

    @pytest.mark.asyncio
    async def test_distinct_blocks_of_one_document_all_survive(
        self, retrieval_service, mock_vector_db_service
    ):
        """The regression a VRID-level merge would cause: a document
        legitimately contributes several chunks, and collapsing on
        virtualRecordId alone would keep exactly one of them."""
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service.collection_registry.resolve_for_query = AsyncMock(
            return_value=["a_records", "b_records"]
        )

        def _point(pid, score, block_id):
            p = MagicMock()
            p.id = pid
            p.payload = {
                "page_content": pid,
                "metadata": {"virtualRecordId": "vr-1", "blockId": block_id},
            }
            p.score = score
            return p

        async def _query_nearest_points(collection_name, requests):
            if collection_name == "a_records":
                return [[_point("blk-1", 0.9, "blk-1"), _point("blk-2", 0.8, "blk-2")]]
            return [[_point("blk-3", 0.7, "blk-3")]]

        mock_vector_db_service.query_nearest_points = AsyncMock(
            side_effect=_query_nearest_points
        )

        results = await retrieval_service._execute_parallel_searches(
            ["query"], models.Filter(must=[]), 10, "org-1"
        )

        assert {r["content"] for r in results} == {"blk-1", "blk-2", "blk-3"}

    @pytest.mark.asyncio
    async def test_merged_batch_is_trimmed_back_to_limit(
        self, retrieval_service, mock_vector_db_service
    ):
        """Each collection is asked for the full limit to preserve recall, so
        the merge can hold N x limit; the caller's top-K contract says trim."""
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service.collection_registry.resolve_for_query = AsyncMock(
            return_value=["a_records", "b_records"]
        )

        def _point(pid, score):
            p = MagicMock()
            p.id = pid
            p.payload = {
                "page_content": pid,
                "metadata": {"virtualRecordId": f"vr-{pid}", "blockId": pid},
            }
            p.score = score
            return p

        async def _query_nearest_points(collection_name, requests):
            prefix = collection_name[0]
            return [[_point(f"{prefix}{i}", 1.0 - i / 10) for i in range(3)]]

        mock_vector_db_service.query_nearest_points = AsyncMock(
            side_effect=_query_nearest_points
        )

        results = await retrieval_service._execute_parallel_searches(
            ["query"], models.Filter(must=[]), 2, "org-1"
        )

        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_every_collection_failing_surfaces_the_error(
        self, retrieval_service, mock_vector_db_service
    ):
        """One unreachable collection degrades; all of them is an outage, and
        reporting it as "no documents found" sends the user off to reword a
        query that was never run."""
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service.collection_registry.resolve_for_query = AsyncMock(
            return_value=["a_records", "b_records"]
        )
        mock_vector_db_service.query_nearest_points = AsyncMock(
            side_effect=ConnectionError("vector db down")
        )

        with patch("app.utils.retry.asyncio.sleep", new_callable=AsyncMock), \
                pytest.raises(VectorSearchUnavailableError) as raised:
            await retrieval_service._execute_parallel_searches(
                ["query"], models.Filter(must=[]), 10, "org-1"
            )
        assert isinstance(raised.value.__cause__, ConnectionError)

    @pytest.mark.asyncio
    async def test_one_collection_failing_still_returns_the_others(
        self, retrieval_service, mock_vector_db_service
    ):
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service.collection_registry.resolve_for_query = AsyncMock(
            return_value=["a_records", "b_records"]
        )

        def _point(pid, score):
            p = MagicMock()
            p.id = pid
            p.payload = {
                "page_content": pid,
                "metadata": {"virtualRecordId": "vr-1", "blockId": pid},
            }
            p.score = score
            return p

        async def _query_nearest_points(collection_name, requests):
            if collection_name == "a_records":
                raise ConnectionError("that one is down")
            return [[_point("survivor", 0.5)]]

        mock_vector_db_service.query_nearest_points = AsyncMock(
            side_effect=_query_nearest_points
        )

        results = await retrieval_service._execute_parallel_searches(
            ["query"], models.Filter(must=[]), 10, "org-1"
        )

        assert [r["content"] for r in results] == ["survivor"]

    @pytest.mark.asyncio
    async def test_points_without_a_virtual_record_id_are_not_collapsed(
        self, retrieval_service, mock_vector_db_service
    ):
        """Missing VRIDs must not all land in one bucket and vanish."""
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service.collection_registry.resolve_for_query = AsyncMock(
            return_value=["a_records", "b_records"]
        )

        def _point(pid, score):
            p = MagicMock()
            p.id = pid
            p.payload = {"page_content": pid, "metadata": {}}
            p.score = score
            return p

        async def _query_nearest_points(collection_name, requests):
            if collection_name == "a_records":
                return [[_point("a1", 0.5)]]
            return [[_point("b1", 0.4)]]

        mock_vector_db_service.query_nearest_points = AsyncMock(
            side_effect=_query_nearest_points
        )

        results = await retrieval_service._execute_parallel_searches(
            ["query"], models.Filter(must=[]), 10, "org-1"
        )

        assert {r["content"] for r in results} == {"a1", "b1"}

    @pytest.mark.asyncio
    async def test_single_collection_search_is_not_vrid_deduped(
        self, retrieval_service, mock_vector_db_service
    ):
        """Chunks of one document share a VRID; collapsing them inside a single
        collection would drop every chunk but one."""
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service.collection_registry.resolve_for_query = AsyncMock(
            return_value=["records"]
        )

        def _point(pid, score):
            p = MagicMock()
            p.id = pid
            p.payload = {
                "page_content": pid,
                "metadata": {"virtualRecordId": "vr-1"},
            }
            p.score = score
            return p

        mock_vector_db_service.query_nearest_points = AsyncMock(
            return_value=[[_point("chunk-1", 0.9), _point("chunk-2", 0.8)]]
        )

        results = await retrieval_service._execute_parallel_searches(
            ["query"], models.Filter(must=[]), 10, "org-1"
        )

        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_no_resolved_collections_searches_nothing(
        self, retrieval_service, mock_vector_db_service
    ):
        """`resolve_for_query` already filters to collections that exist, so an
        empty result means there is nowhere with anything to find. Falling back
        to a fabricated name would, under a per-org or per-connector strategy,
        query a collection belonging to nobody."""
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service.collection_registry.resolve_for_query = AsyncMock(return_value=[])
        mock_vector_db_service.query_nearest_points = AsyncMock(return_value=[[]])

        results = await retrieval_service._execute_parallel_searches(
            ["query"], models.Filter(must=[]), 10, "org-1"
        )

        assert results == []
        mock_vector_db_service.query_nearest_points.assert_not_awaited()


class TestGetUserCached:
    @pytest.mark.asyncio
    async def test_cache_miss_fetches_from_db(self, retrieval_service, mock_graph_provider):
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "user@test.com"}
        result = await retrieval_service._get_user_cached("user1", "org-1")
        assert result["email"] == "user@test.com"
        mock_graph_provider.get_user_by_user_id.assert_called_once_with("user1", raise_on_error=True, org_id="org-1")

    @pytest.mark.asyncio
    async def test_a_failed_lookup_is_an_unavailable_permission_check(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        import app.modules.retrieval.retrieval_service as mod
        from app.exceptions.graph_db_exceptions import (
            PermissionVerificationUnavailableError,
        )

        mock_graph_provider.get_user_by_user_id.side_effect = RuntimeError("graph down")
        with pytest.raises(PermissionVerificationUnavailableError):
            await retrieval_service._get_user_cached("user1", "org-1")
        assert ("user1", "org-1") not in mod._user_cache

    @pytest.mark.asyncio
    async def test_a_missing_user_is_none_and_is_not_cached(self, retrieval_service, mock_graph_provider) -> None:
        import app.modules.retrieval.retrieval_service as mod

        mock_graph_provider.get_user_by_user_id.return_value = None
        assert await retrieval_service._get_user_cached("nobody", "org-1") is None
        assert ("nobody", "org-1") not in mod._user_cache

    @pytest.mark.asyncio
    async def test_cache_hit_returns_cached(self, retrieval_service, mock_graph_provider):
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "cached@test.com"}
        await retrieval_service._get_user_cached("user1", "org-1")
        await retrieval_service._get_user_cached("user1", "org-1")
        # Should only call DB once (second is cache hit)
        mock_graph_provider.get_user_by_user_id.assert_called_once()

    @pytest.mark.asyncio
    async def test_cache_expiry(self, retrieval_service, mock_graph_provider):
        import app.modules.retrieval.retrieval_service as mod
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "old@test.com"}
        await retrieval_service._get_user_cached("user1", "org-1")

        # Manually expire the cache entry
        mod._user_cache[("user1", "org-1")] = ({"email": "old@test.com"}, time.time() - 400)

        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "new@test.com"}
        result = await retrieval_service._get_user_cached("user1", "org-1")
        assert result["email"] == "new@test.com"
        assert mock_graph_provider.get_user_by_user_id.call_count == 2

    @pytest.mark.asyncio
    async def test_cache_size_limit(self, retrieval_service, mock_graph_provider):
        import app.modules.retrieval.retrieval_service as mod
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "test@test.com"}

        # Fill cache to exactly the limit
        for i in range(mod.MAX_USER_CACHE_SIZE):
            mod._user_cache[(f"user_{i}", "org-1")] = ({"email": f"u{i}@test.com"}, time.time())

        # Adding one more should trigger eviction
        await retrieval_service._get_user_cached("new_user", "org-1")
        # Cache should have evicted the oldest entry: size = MAX + 1 then one removed = MAX
        assert len(mod._user_cache) <= mod.MAX_USER_CACHE_SIZE + 1


# ============================================================================
# search_with_filters (orchestration logic)
# ============================================================================

class TestSearchWithFilters:
    @pytest.mark.asyncio
    async def test_raises_when_no_graph_provider(self, retrieval_service):
        retrieval_service.graph_provider = None
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == Status.ERROR.value

    @pytest.mark.asyncio
    async def test_returns_404_when_no_accessible_records(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {}
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == Status.ACCESSIBLE_RECORDS_NOT_FOUND.value
        assert result["status_code"] == 404
        assert result["message"] == ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE

    @pytest.mark.asyncio
    async def test_a_failed_permission_read_shows_nothing_and_says_why(
        self, retrieval_service, mock_graph_provider
    ):
        """A graph outage used to arrive here as {} and be reported as "no
        documents are available, upload some", which is wrong and unactionable."""
        mock_graph_provider.get_accessible_virtual_record_ids.side_effect = RuntimeError("graph down")
        retrieval_service._execute_parallel_searches = AsyncMock()

        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )

        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert result["status_code"] == 503
        assert result["message"] == PERMISSION_CHECK_UNAVAILABLE_MESSAGE
        assert result["searchResults"] == []
        retrieval_service._execute_parallel_searches.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failed_user_lookup_shows_nothing_and_says_why(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        """The lookup answers None on a graph error unless asked to raise, and
        with no user key every hit was denied: "no relevant documents found"."""
        from app.services.graph_db.interface.graph_db_provider import AccessCheck

        async def lookup(_user_id, *, raise_on_error=False) -> None:
            if raise_on_error:
                raise RuntimeError("graph down")

        mock_graph_provider.get_user_by_user_id = AsyncMock(side_effect=lookup)
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.check_access = AsyncMock(
            side_effect=lambda user_key, _org_id, *, node_ids=(), **_kwargs: AccessCheck(
                node_ids=frozenset(node_ids) if user_key else frozenset()
            ),
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[{
            "score": 0.9, "content": "body", "citationType": "vectordb|document",
            "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
        }])

        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )

        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert result["status_code"] == 503
        assert result["message"] == PERMISSION_CHECK_UNAVAILABLE_MESSAGE
        assert result["searchResults"] == []
        retrieval_service._execute_parallel_searches.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user", [None, {"email": "u@t.com"}], ids=["no-user", "no-key"])
    async def test_hits_are_not_checked_without_a_user_key(
        self, retrieval_service, mock_graph_provider, user
    ) -> None:
        """The scope was read for this user, so a lookup that names no key did
        not answer; checking the hits as nobody would deny them all."""
        mock_graph_provider.get_user_by_user_id.return_value = user
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        retrieval_service._execute_parallel_searches = AsyncMock()

        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )

        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert result["message"] == PERMISSION_CHECK_UNAVAILABLE_MESSAGE
        retrieval_service._execute_parallel_searches.assert_not_called()
        mock_graph_provider.check_access.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_user_who_does_not_exist_reaches_nothing(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        """A missing user is a denial, not an outage: nothing is accessible."""
        mock_graph_provider.get_user_by_user_id.return_value = None
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {}

        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="nobody", org_id="o1"
        )

        assert result["status"] == Status.ACCESSIBLE_RECORDS_NOT_FOUND.value
        assert result["message"] == ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE

    @pytest.mark.asyncio
    async def test_search_asks_for_the_strict_permission_read(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {}
        await retrieval_service.search_with_filters(queries=["test"], user_id="u1", org_id="o1")

        kwargs = mock_graph_provider.get_accessible_virtual_record_ids.await_args.kwargs
        assert kwargs.get("raise_on_error") is True

    def test_the_gateway_lets_the_storage_outage_message_through(self) -> None:
        """A full storage outage answers 503 with a sentence written for the reader. Node repeats it only when its
        allowlist holds it word for word; without it the caller is told something generic and the outage is lost."""
        gateway = Path(__file__).resolve().parents[6] / "backend/nodejs/apps/src/libs/errors/reader-friendly.ts"
        assert SEARCH_STORAGE_OUTAGE_MESSAGE in gateway.read_text(encoding="utf-8")

    def test_the_gateway_lets_the_permission_message_through(self):
        """Node repeats a 503's message only when it is on its allowlist, and
        shows "briefly unavailable" otherwise. The two copies must match."""
        gateway = (
            Path(__file__).resolve().parents[6]
            / "backend/nodejs/apps/src/libs/errors/reader-friendly.ts"
        )
        if not gateway.exists():
            pytest.skip("the Node sources are not in this checkout")
        assert PERMISSION_CHECK_UNAVAILABLE_MESSAGE in gateway.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_explicit_none_limit_falls_back_to_the_default(
        self, retrieval_service, mock_graph_provider
    ):
        """The prefetch path forwards the request's optional `limit` verbatim, so
        `None` arrives here explicitly and the default argument cannot cover it.
        It used to survive into HybridSearchRequest (a plain dataclass, no
        validation) and blow up on `req.limit * 2`, which the broad except logged
        as "Filtered search failed" and turned into an empty result set -- the
        turn then answered with no retrieved context and no visible error.
        """
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1", limit=None
        )

        passed_limit = retrieval_service._execute_parallel_searches.await_args.args[2]
        assert passed_limit == DEFAULT_SEARCH_LIMIT
        assert passed_limit is not None

    @pytest.mark.asyncio
    async def test_explicit_limit_is_respected(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1", limit=7
        )

        assert retrieval_service._execute_parallel_searches.await_args.args[2] == 7

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_search_results(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == Status.EMPTY_RESPONSE.value

    @pytest.mark.asyncio
    async def test_success_response_does_not_expose_accessible_record_map(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "user@test.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {"_key": "rec1", "virtualRecordId": "vr1", "origin": "drive", "recordName": "Doc"}
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "c",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])

        result = await retrieval_service.search_with_filters(queries=["t"], user_id="u1", org_id="o1")

        assert result["status"] == Status.SUCCESS.value
        assert "accessible_virtual_id_to_record_id" not in result

    @pytest.mark.asyncio
    async def test_successful_search_returns_enriched_results(
        self, retrieval_service, mock_graph_provider, mock_vector_db_service
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "user@test.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "google_drive",
                "recordName": "Test Doc",
                "webUrl": "https://example.com/doc",
                "mimeType": "application/pdf",
                "connectorName": "gdrive",
                "connectorId": "conn-123",
                "kbId": "kb1",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.95,
                "content": "test content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == Status.SUCCESS.value
        assert result["status_code"] == 200
        assert len(result["searchResults"]) == 1
        sr = result["searchResults"][0]
        assert sr["metadata"]["recordId"] == "rec1"
        assert sr["metadata"]["origin"] == "google_drive"
        assert sr["metadata"]["recordName"] == "Test Doc"
        assert sr["metadata"]["connectorId"] == "conn-123"
        assert sr["metadata"]["mimeType"] == "application/pdf"

    @staticmethod
    def _two_hits(mock_graph_provider, retrieval_service) -> None:
        """The old enumeration admits two records; each has one hit."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {
            "vr-open": "rec-open", "vr-restricted": "rec-restricted",
        }
        mock_graph_provider.get_user_by_user_id.return_value = {"id": "user-key", "email": "u@test.com"}
        mock_graph_provider.get_records_by_record_ids.side_effect = lambda ids, _org, **_: [
            {
                "_key": rid, "virtualRecordId": rid.replace("rec", "vr"), "origin": "CONNECTOR",
                "recordName": rid, "webUrl": f"https://example.com/{rid}", "mimeType": "text/html",
            }
            for rid in ids
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {"score": 0.9, "content": "a", "metadata": {"virtualRecordId": "vr-open", "orgId": "o1"}},
            {"score": 0.8, "content": "b", "metadata": {"virtualRecordId": "vr-restricted", "orgId": "o1"}},
        ])

    @pytest.mark.asyncio
    async def test_a_hit_the_permission_model_denies_is_dropped(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        """The enumeration is the old model's, which admits a RESTRICTED page
        to every member of its space."""
        self._two_hits(mock_graph_provider, retrieval_service)
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(node_ids=frozenset({"rec-open"})),
        )

        result = await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1")

        assert [r["metadata"]["recordId"] for r in result["searchResults"]] == ["rec-open"]
        key, org = mock_graph_provider.check_access.await_args.args
        ids = mock_graph_provider.check_access.await_args.kwargs["node_ids"]
        assert (key, org, sorted(ids)) == ("user-key", "o1", ["rec-open", "rec-restricted"])

    @pytest.mark.asyncio
    async def test_a_class_unit_hit_in_a_file_the_user_cannot_read_is_dropped(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        """A class header unit is a group point; it is checked by its record like any other hit,
        so a hidden class reaches no chat answer and no code-graph tool."""
        self._two_hits(mock_graph_provider, retrieval_service)
        class_unit = {"blockGroupIndex": 0, "isBlockGroup": True, "isBlock": False, "unitKind": "class"}
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {"score": 0.9, "content": "class Open:", "metadata": {"virtualRecordId": "vr-open", "orgId": "o1",
                                                                  **class_unit}},
            {"score": 0.8, "content": "class Hidden:", "metadata": {"virtualRecordId": "vr-restricted",
                                                                    "orgId": "o1", **class_unit}},
        ])
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(node_ids=frozenset({"rec-open"})),
        )

        result = await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1")

        assert [r["content"] for r in result["searchResults"]] == ["class Open:"]

    @pytest.mark.asyncio
    async def test_a_failed_hit_check_says_so_instead_of_answering_empty(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        self._two_hits(mock_graph_provider, retrieval_service)
        mock_graph_provider.check_access = AsyncMock(side_effect=RuntimeError("graph down"))

        result = await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1")

        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value

    @pytest.mark.asyncio
    async def test_gmail_url_template_replacement(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "alice@corp.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "gmail",
                "connectorName": "GMAIL", "connectorId": "app-gmail",
                "recordName": "Email Subject",
                "webUrl": "https://mail.google.com/mail?authuser={user.email}",
                "mimeType": "text/html",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "email body",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        sr = result["searchResults"][0]
        assert sr["metadata"]["webUrl"] == "https://mail.google.com/mail?authuser=alice@corp.com"

    @pytest.mark.asyncio
    async def test_kb_filter_applied_to_response(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "drive",
                "recordName": "Doc", "webUrl": "https://x.com",
                "mimeType": "text/plain",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "text",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1",
            filter_groups={"kb": ["kb-123"]}
        )
        assert result.get("appliedFilters") == {"kb": ["kb-123"], "kb_count": 1}

    @pytest.mark.asyncio
    async def test_vector_db_empty_error_agent_mode(self, retrieval_service, mock_graph_provider):
        from app.sources.client.http.exception.exception import VectorDBEmptyError
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        retrieval_service._execute_parallel_searches = AsyncMock(side_effect=VectorDBEmptyError())
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == Status.VECTOR_DB_EMPTY.value

    @pytest.mark.asyncio
    async def test_vector_db_empty_error_non_agent(self, retrieval_service, mock_graph_provider):
        from app.sources.client.http.exception.exception import VectorDBEmptyError
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        retrieval_service._execute_parallel_searches = AsyncMock(side_effect=VectorDBEmptyError())
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == Status.VECTOR_DB_EMPTY.value

    @pytest.mark.asyncio
    async def test_generic_exception_returns_error(self, retrieval_service, mock_graph_provider):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        retrieval_service._execute_parallel_searches = AsyncMock(
            side_effect=RuntimeError("unexpected")
        )
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == Status.ERROR.value

    @pytest.mark.asyncio
    async def test_search_with_filters_value_error_is_generic(self, retrieval_service, mock_graph_provider):
        """A ValueError's text is logged, not returned: it can name internals."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        error = ValueError("SENTINEL collection records_internal has no dense vectors")
        retrieval_service._execute_parallel_searches = AsyncMock(side_effect=error)
        retrieval_service.logger = MagicMock()

        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )

        assert result["status"] == Status.ERROR.value
        assert result["status_code"] == 500
        assert "SENTINEL" not in result["message"]
        assert result["message"] == "Unexpected server error during search."
        log_call = retrieval_service.logger.error.call_args
        assert log_call.kwargs["exc_info"] is True
        assert error in log_call.args

    @pytest.mark.asyncio
    async def test_generic_exception_with_tool_ids_returns_error(
        self, retrieval_service, mock_graph_provider
    ):
        """An empty dict read as a successful empty search to the KG tool."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        retrieval_service._execute_parallel_searches = AsyncMock(
            side_effect=RuntimeError("unexpected")
        )
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1",
            virtual_record_ids_from_tool=["vr1"]
        )
        assert result["status"] == Status.ERROR.value
        assert result["status_code"] == 500
        assert result["searchResults"] == []

    @pytest.mark.asyncio
    async def test_tool_ids_are_intersected_with_accessible_before_the_vector_query(
        self, retrieval_service, mock_graph_provider, mock_vector_db_service
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {
            "vr1": "rec1", "vr3": "rec3",
        }
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1",
            virtual_record_ids_from_tool=["vr1", "vr2", "vr3", "vr1"],
        )

        must = mock_vector_db_service.filter_collection.call_args.kwargs["must"]
        assert must["virtualRecordId"] == ["vr1", "vr3"]

    @pytest.mark.asyncio
    async def test_tool_ids_outside_the_accessible_set_skip_the_vector_query(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1",
            virtual_record_ids_from_tool=["vr9"],
        )

        assert result["status"] == Status.ACCESSIBLE_RECORDS_NOT_FOUND.value
        retrieval_service._execute_parallel_searches.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_filters_incomplete_results(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1",
                "origin": "drive", "recordName": "Good Doc",
                "webUrl": "https://x.com", "mimeType": "text/plain",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            # Complete result
            {
                "score": 0.9, "content": "good content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            },
            # Result with empty content (should be filtered)
            {
                "score": 0.8, "content": "",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            },
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        # Only the complete result should survive
        assert len(result["searchResults"]) == 1
        assert result["searchResults"][0]["content"] == "good content"

    @pytest.mark.asyncio
    async def test_tool_provided_virtual_ids_use_must_filter(
        self, retrieval_service, mock_graph_provider, mock_vector_db_service
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1",
            virtual_record_ids_from_tool=["vr1"]
        )
        # Should use must filter (not should)
        call_args = mock_vector_db_service.filter_collection.call_args
        assert "virtualRecordId" in call_args.kwargs.get("must", {})

    @pytest.mark.asyncio
    async def test_missing_mimetype_file_record_fetches_file(
        self, retrieval_service, mock_graph_provider
    ):
        """Record with missing mimeType and recordType=FILE adds to file_record_ids_to_fetch."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "connectorName": "DRIVE", "connectorId": "app-drive",   # a source that keeps its link
                "origin": "google_drive",
                "recordName": "NoMime.bin",
                "webUrl": "https://example.com/doc",
                "recordType": "FILE",
                # mimeType intentionally absent
            }
        ]
        # the files collection is fetched in one batched query, not per record
        mock_graph_provider.get_nodes_by_field_in.return_value = [{
            "id": "rec1",
            "webUrl": "https://example.com/file",
            "mimeType": "application/pdf",
        }]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "file content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == "success"
        # The file fetch should have been one batched call on FILES
        from app.config.constants.arangodb import CollectionNames
        mock_graph_provider.get_nodes_by_field_in.assert_called_once_with(
            CollectionNames.FILES.value, "id", ["rec1"]
        )
        sr = result["searchResults"][0]
        assert sr["metadata"]["mimeType"] == "application/pdf"
        assert sr["metadata"]["webUrl"] == "https://example.com/file"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mime", ["application/pdf", None])
    async def test_a_link_the_record_hides_is_its_page_on_every_part_of_the_answer(
        self, retrieval_service, mock_graph_provider, mime
    ) -> None:
        """One meaning for hideWeburl: the hit, the record and the file lookup give the record's page, never the
        stored console link, even for a source that keeps its links."""
        console = "https://console.aws.example/s3/buckets/fin/Board%20Only/plan.pdf"
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [{
            "_key": "rec1", "virtualRecordId": "vr1", "connectorName": "S3", "connectorId": "app-s3", "origin": "CONNECTOR",
            "recordName": "plan.pdf", "webUrl": console, "hideWeburl": True, "recordType": "FILE",
            **({"mimeType": mime} if mime else {}),
        }]
        mock_graph_provider.get_nodes_by_field_in.return_value = [
            {"id": "rec1", "webUrl": console, "mimeType": "application/pdf"},
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[{
            "score": 0.9, "content": "c", "citationType": "vectordb|document",
            "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
        }])
        result = await retrieval_service.search_with_filters(queries=["test"], user_id="u1", org_id="o1")
        assert "Board%20Only" not in str(result)
        hit = result["searchResults"][0]["metadata"]
        assert (hit["webUrl"], hit["hideWeburl"]) == ("/record/rec1", True)
        assert [r.get("webUrl") for r in result.get("records") or []] in ([], ["/record/rec1"])

    @pytest.mark.asyncio
    async def test_a_hit_whose_file_is_looked_up_keeps_its_rank_among_equal_scores(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        """Equal scores keep the search's order even when the first hit's file is fetched after the others: the
        passages and the records both list it first."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr-a": "rec-a", "vr-b": "rec-b"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {"_key": "rec-a", "virtualRecordId": "vr-a", "origin": "google_drive", "recordName": "A.bin",
             "webUrl": "https://example.com/a", "recordType": "FILE"},          # no mimeType: its file is fetched
            {"_key": "rec-b", "virtualRecordId": "vr-b", "origin": "google_drive", "recordName": "B.pdf",
             "webUrl": "https://example.com/b", "recordType": "FILE", "mimeType": "application/pdf"},
        ]
        mock_graph_provider.get_nodes_by_field_in.return_value = [
            {"id": "rec-a", "webUrl": "https://example.com/a-file", "mimeType": "application/pdf"},
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {"score": 0.9, "content": "first", "citationType": "vectordb|document",
             "metadata": {"virtualRecordId": "vr-a", "orgId": "o1"}},
            {"score": 0.9, "content": "second", "citationType": "vectordb|document",
             "metadata": {"virtualRecordId": "vr-b", "orgId": "o1"}},
        ])
        result = await retrieval_service.search_with_filters(queries=["test"], user_id="u1", org_id="o1")
        assert [r["content"] for r in result["searchResults"]] == ["first", "second"]
        assert [r["_key"] for r in result["records"]] == ["rec-a", "rec-b"]

    @pytest.mark.asyncio
    async def test_missing_mimetype_mail_record_fetches_mail(
        self, retrieval_service, mock_graph_provider
    ):
        """Record with missing mimeType and recordType=MAIL adds to mail_record_ids_to_fetch."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "alice@corp.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "gmail",
                "connectorName": "GMAIL", "connectorId": "app-gmail",
                "recordName": "Email Subject",
                "webUrl": "https://example.com/mail",
                "recordType": "MAIL",
                # mimeType intentionally absent
            }
        ]
        mock_graph_provider.get_nodes_by_field_in.return_value = [{
            "id": "rec1",
            "webUrl": "https://mail.google.com/mail?authuser={user.email}#inbox/123",
            "mimeType": "text/html",
        }]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "email body",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == "success"
        from app.config.constants.arangodb import CollectionNames
        mock_graph_provider.get_nodes_by_field_in.assert_called_once_with(
            CollectionNames.MAILS.value, "id", ["rec1"]
        )
        sr = result["searchResults"][0]
        # Mail mimeType should default to text/html
        assert sr["metadata"]["mimeType"] == "text/html"
        # Gmail URL template should be replaced with user email
        assert sr["metadata"]["webUrl"] == "https://mail.google.com/mail?authuser=alice@corp.com#inbox/123"

    @pytest.mark.asyncio
    async def test_missing_weburl_file_record_fetches_file(
        self, retrieval_service, mock_graph_provider
    ):
        """Record with mimeType but missing webUrl and recordType=FILE fetches from files collection."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "connectorName": "DRIVE", "connectorId": "app-drive",   # a source that keeps its link
                "origin": "sharepoint",
                "recordName": "Doc.pdf",
                "mimeType": "application/pdf",
                "recordType": "FILE",
                # webUrl intentionally absent
            }
        ]
        mock_graph_provider.get_nodes_by_field_in.return_value = [{
            "id": "rec1",
            "webUrl": "https://sharepoint.com/doc",
            "mimeType": "application/pdf",
        }]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.85,
                "content": "doc content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == "success"
        sr = result["searchResults"][0]
        assert sr["metadata"]["webUrl"] == "https://sharepoint.com/doc"

    @staticmethod
    def _sql_table_without_link(mock_graph_provider) -> None:
        """A PostgreSQL table indexed while FRONTEND_PUBLIC_URL was unset: its webUrl is ""."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "CONNECTOR",
                "recordName": "mx_keep",
                "recordType": "SQL_TABLE",
                "mimeType": "application/vnd.sql.table",
                "connectorName": "POSTGRESQL", "connectorId": "app-postgresql",
                "webUrl": "",
            }
        ]

    @pytest.mark.asyncio
    async def test_a_record_with_no_link_that_is_not_a_file_or_mail_is_still_a_hit(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        self._sql_table_without_link(mock_graph_provider)
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "Scenario matrix keep note",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1", "blockType": "table_row"},
            }
        ])

        result = await retrieval_service.search_with_filters(
            queries=["keep note"], user_id="u1", org_id="o1"
        )

        assert result["status"] == Status.SUCCESS.value
        [hit] = result["searchResults"]
        assert hit["metadata"]["recordId"] == "rec1"
        assert hit["metadata"]["webUrl"] == ""
        mock_graph_provider.get_nodes_by_field_in.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_sql_table_with_no_link_reaches_the_knowledge_search_flattening(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        """The search API runs with knowledge_search=True; a table's row hits must be flattened, not dropped."""
        self._sql_table_without_link(mock_graph_provider)
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "Scenario matrix keep note",
                "citationType": "vectordb|document",
                "metadata": {
                    "virtualRecordId": "vr1", "orgId": "o1", "blockId": "row-1",
                    "isBlock": True, "isBlockGroup": False, "blockType": "table_row",
                },
            }
        ])
        row = {
            "score": 0.9,
            "content": "Scenario matrix keep note",
            "citationType": "vectordb|document",
            "virtual_record_id": "vr1",
            "metadata": {
                "virtualRecordId": "vr1", "orgId": "o1", "origin": "CONNECTOR",
                "recordName": "mx_keep", "recordId": "rec1",
                "mimeType": "application/vnd.sql.table",
            },
        }
        from app.models.blocks import GroupType

        async def fake_get_record(vid, vid_to_record, *_args) -> None:
            vid_to_record[vid] = {"record_type": "SQL_TABLE"}

        flatten = AsyncMock(return_value=[
            {"block_type": GroupType.TABLE.value, "content": ("DDL", [row])},
        ])
        with patch("app.modules.retrieval.retrieval_service.get_record",
                   new=AsyncMock(side_effect=fake_get_record)), \
             patch("app.modules.retrieval.retrieval_service.get_flattened_results", new=flatten):
            result = await retrieval_service.search_with_filters(
                queries=["keep note"], user_id="u1", org_id="o1", knowledge_search=True,
            )

        assert flatten.await_count == 1
        [flattened_input] = flatten.await_args.args[0]
        assert flattened_input["metadata"]["recordId"] == "rec1"
        assert [hit["virtual_record_id"] for hit in result["searchResults"]] == ["vr1"]

    @pytest.mark.asyncio
    async def test_virtual_to_record_map_carries_substituted_weburl(
        self, retrieval_service, mock_graph_provider
    ):
        """The chat citation path reads webUrl off this map, not off the metadata."""
        template = "https://mail.google.com/mail?authuser={user.email}#all/m1"
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "alice@corp.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "gmail",
                "connectorName": "GMAIL WORKSPACE", "connectorId": "app-gmail-workspace",
                "recordName": "resume.pdf", "recordType": "FILE",
                "mimeType": "application/pdf", "webUrl": template,
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "resume content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        expected = "https://mail.google.com/mail?authuser=alice@corp.com#all/m1"
        assert result["virtual_to_record_map"]["vr1"]["webUrl"] == expected
        assert result["searchResults"][0]["metadata"]["webUrl"] == expected

    @pytest.mark.asyncio
    async def test_gmail_attachment_file_record_gets_user_email(
        self, retrieval_service, mock_graph_provider
    ):
        """A Gmail attachment is a FILE record carrying the mail placeholder."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "alice@corp.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "gmail",
                "connectorName": "GMAIL", "connectorId": "app-gmail",
                "recordName": "resume.pdf",
                "recordType": "FILE",
                # webUrl and mimeType intentionally absent -- forces the files fetch
            }
        ]
        mock_graph_provider.get_nodes_by_field_in.return_value = [{
            "id": "rec1",
            "webUrl": "https://mail.google.com/mail?authuser={user.email}#all/m1",
            "mimeType": "application/pdf",
        }]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.85,
                "content": "resume content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        sr = result["searchResults"][0]
        assert sr["metadata"]["webUrl"] == (
            "https://mail.google.com/mail?authuser=alice@corp.com#all/m1"
        )

    @pytest.mark.asyncio
    async def test_missing_weburl_mail_record_fetches_mail(
        self, retrieval_service, mock_graph_provider
    ):
        """Record with mimeType but missing webUrl and recordType=MAIL fetches from mails collection."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "connectorName": "DRIVE", "connectorId": "app-drive",   # a source that keeps its link
                "origin": "gmail",
                "recordName": "Mail Subject",
                "mimeType": "text/html",
                "recordType": "MAIL",
                # webUrl intentionally absent
            }
        ]
        mock_graph_provider.get_nodes_by_field_in.return_value = [{
            "id": "rec1",
            "webUrl": "https://mail.google.com/mail/123",
        }]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.85,
                "content": "mail content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == "success"
        sr = result["searchResults"][0]
        assert sr["metadata"]["webUrl"] == "https://mail.google.com/mail/123"

    @pytest.mark.asyncio
    async def test_batch_file_and_mail_fetching(
        self, retrieval_service, mock_graph_provider
    ):
        """Multiple records with missing mimeType: one FILE and one MAIL, both fetched in batch."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {
            "vr1": "rec1", "vr2": "rec2"
        }
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "google_drive",
                "recordName": "File.bin",
                "webUrl": "https://drive.google.com/doc",
                "recordType": "FILE",
                # no mimeType
            },
            {
                "_key": "rec2",
                "virtualRecordId": "vr2",
                "origin": "gmail",
                "connectorName": "GMAIL", "connectorId": "app-gmail",
                "recordName": "Mail Subject",
                "webUrl": "https://mail.google.com/x",
                "recordType": "MAIL",
                # no mimeType
            },
        ]

        async def mock_batch(collection, field, values):
            if collection == "files":
                return [{"id": "rec1", "webUrl": "https://drive.google.com/file",
                         "mimeType": "application/pdf"}]
            elif collection == "mails":
                return [{"id": "rec2",
                         "webUrl": "https://mail.google.com/mail?authuser={user.email}#inbox/456"}]
            return []

        mock_graph_provider.get_nodes_by_field_in = AsyncMock(side_effect=mock_batch)

        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "file content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            },
            {
                "score": 0.8, "content": "mail content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr2", "orgId": "o1"},
            },
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == "success"
        assert len(result["searchResults"]) == 2
        # File result should have PDF mimeType
        file_sr = [sr for sr in result["searchResults"] if sr["content"] == "file content"][0]
        assert file_sr["metadata"]["mimeType"] == "application/pdf"
        # Mail result should have text/html mimeType and the URL replaced
        mail_sr = [sr for sr in result["searchResults"] if sr["content"] == "mail content"][0]
        assert mail_sr["metadata"]["mimeType"] == "text/html"
        assert mail_sr["metadata"]["webUrl"] == "https://mail.google.com/mail?authuser=u@t.com#inbox/456"

    @pytest.mark.asyncio
    async def test_empty_fetched_records_returns_404(
        self, retrieval_service, mock_graph_provider
    ):
        """When get_records_by_record_ids returns empty list, should return 404."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = []
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status_code"] == 404
        assert result["status"] == "accessible_records_not_found"

    @pytest.mark.asyncio
    async def test_virtual_to_record_mapping_exception_reraises(
        self, retrieval_service, mock_graph_provider
    ):
        """Exception in _create_virtual_to_record_mapping is re-raised (caught by outer except)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "drive",
                "recordName": "Doc",
                "webUrl": "https://x.com",
                "mimeType": "text/plain",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        # Patch _create_virtual_to_record_mapping to raise
        retrieval_service._create_virtual_to_record_mapping = MagicMock(
            side_effect=RuntimeError("mapping error")
        )
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        # The exception is caught by the outer except and returns error status
        assert result["status"] == "error"

    @pytest.mark.asyncio
    async def test_empty_unique_record_ids_returns_404(
        self, retrieval_service, mock_graph_provider
    ):
        """When virtual_to_record_map produces no unique record IDs, return 404."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        # Return records with None _key so unique_record_ids will be empty
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {"_key": None, "virtualRecordId": "vr1"}
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status_code"] == 404

    @pytest.mark.asyncio
    async def test_knowledge_search_with_block_groups(
        self, retrieval_service, mock_graph_provider, mock_blob_store
    ):
        """knowledge_search=True with isBlockGroup in metadata triggers get_record and get_flattened_results."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "google_drive",
                "recordName": "Doc",
                "webUrl": "https://example.com/doc",
                "mimeType": "application/pdf",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "block group content",
                "citationType": "vectordb|document",
                "metadata": {
                    "virtualRecordId": "vr1",
                    "orgId": "o1",
                    "isBlockGroup": True,
                },
            }
        ])

        # Mock get_record to populate the virtual_record_id_to_record dict
        async def mock_get_record(vid, vid_to_record, blob_store, org_id, vtr_map):
            vid_to_record[vid] = {"recordName": "Doc", "blocks": []}

        # Mock get_flattened_results to return TABLE-type results
        from app.models.blocks import GroupType
        mock_flattened = [
            {
                "block_type": GroupType.TABLE.value,
                "content": ("Table summary", [
                    {
                        "score": 0.88,
                        "content": "table row content",
                        "citationType": "vectordb|document",
                        "metadata": {
                            "virtualRecordId": "vr1",
                            "orgId": "o1",
                            "origin": "google_drive",
                            "recordName": "Doc",
                            "recordId": "rec1",
                            "mimeType": "application/pdf",
                        },
                    }
                ]),
            },
            {
                "block_type": "text",
                "score": 0.85,
                "content": "text result",
                "citationType": "vectordb|document",
                "metadata": {
                    "virtualRecordId": "vr1",
                    "orgId": "o1",
                    "origin": "google_drive",
                    "recordName": "Doc",
                    "recordId": "rec1",
                    "mimeType": "application/pdf",
                },
            },
        ]

        with patch("app.modules.retrieval.retrieval_service.get_record", new=AsyncMock(side_effect=mock_get_record)), \
             patch("app.modules.retrieval.retrieval_service.get_flattened_results", new=AsyncMock(return_value=mock_flattened)):
            result = await retrieval_service.search_with_filters(
                queries=["test"], user_id="u1", org_id="o1",
                knowledge_search=True,
            )
        assert result["status"] == "success"
        # TABLE children and text result should be in final_search_results
        contents = [sr["content"] for sr in result["searchResults"]]
        assert "table row content" in contents
        assert "text result" in contents

    @pytest.mark.asyncio
    async def test_a_record_whose_stored_file_is_gone_is_left_out(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock
    ) -> None:
        """One lost file must not fail a search for everybody whose hits include that record."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1", "vr2": "rec2"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {"_key": f"rec{n}", "virtualRecordId": f"vr{n}", "origin": "UPLOAD", "recordName": f"Doc {n}",
             "webUrl": "https://example.com/doc", "mimeType": "application/pdf"}
            for n in (1, 2)
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {"score": 0.9, "content": "gone", "citationType": "vectordb|document",
             "metadata": {"virtualRecordId": "vr1", "orgId": "o1", "isBlockGroup": True}},
            {"score": 0.8, "content": "still here", "citationType": "vectordb|document",
             "metadata": {"virtualRecordId": "vr2", "orgId": "o1", "origin": "UPLOAD", "recordName": "Doc 2",
                          "recordId": "rec2", "mimeType": "application/pdf"}},
        ])
        gone = AsyncMock(side_effect=StorageDocumentNotFoundError("404"))
        with patch("app.modules.retrieval.retrieval_service.get_record", new=gone):
            result = await retrieval_service.search_with_filters(
                queries=["test"], user_id="u1", org_id="o1", knowledge_search=True,
            )
        gone.assert_awaited()
        assert result["status"] == "success"
        assert [sr["content"] for sr in result["searchResults"]] == ["still here"]
        assert [r["_key"] for r in result["records"]] == ["rec2"], "a left-out record is not listed"
        assert "searchIncomplete" not in result, "a record the store says is gone is an answer, not an outage"

    @pytest.mark.asyncio
    async def test_a_record_whose_storage_cannot_say_is_left_out_and_the_page_says_so(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Storage could not tell whether one record's stored text exists (its mapping re-read failed after a 404).
        That record is unknown, not gone: the search still answers with the others, says it may have missed
        documents, and logs the record at ERROR. It is never silent and never fails the whole search."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1", "vr2": "rec2"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {"_key": f"rec{n}", "virtualRecordId": f"vr{n}", "origin": "UPLOAD", "recordName": f"Doc {n}",
             "webUrl": "https://example.com/doc", "mimeType": "application/pdf"}
            for n in (1, 2)
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {"score": 0.9, "content": "unknown", "citationType": "vectordb|document",
             "metadata": {"virtualRecordId": "vr1", "orgId": "o1", "isBlockGroup": True}},
            {"score": 0.8, "content": "still here", "citationType": "vectordb|document",
             "metadata": {"virtualRecordId": "vr2", "orgId": "o1", "origin": "UPLOAD", "recordName": "Doc 2",
                          "recordId": "rec2", "mimeType": "application/pdf"}},
        ])
        retrieval_service.logger = logging.getLogger("tests.retrieval.storage")
        down = AsyncMock(side_effect=StorageLookupUnavailableError("mapping-secret not re-read"))
        with patch("app.modules.retrieval.retrieval_service.get_record", new=down), \
                caplog.at_level(logging.DEBUG, logger="tests.retrieval.storage"):
            result = await retrieval_service.search_with_filters(
                queries=["test"], user_id="u1", org_id="o1", knowledge_search=True,
            )
        down.assert_awaited()
        assert result["status"] == "success"
        assert [sr["content"] for sr in result["searchResults"]] == ["still here"]
        assert result["searchIncomplete"] == SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert result["message"] == SEARCH_STORAGE_UNAVAILABLE_MESSAGE, "never 'Relevant records retrieved' when some could not be read"
        assert result["searchDegraded"] is True
        assert result["storageIncomplete"] is True
        assert [r["_key"] for r in result["records"]] == ["rec2"], "a left-out record is not listed"
        lines = [r for r in caplog.records if r.getMessage() == "search.record_storage_unavailable"]
        assert [r.levelno for r in lines] == [logging.ERROR]
        assert getattr(lines[0], "record_id", None) == "rec1" or "rec1" in str(lines[0].__dict__)
        assert_text_free(lines, "mapping-secret")

    @pytest.mark.asyncio
    async def test_when_storage_cannot_say_for_every_record_the_answer_is_an_outage_not_an_empty_one(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock,
    ) -> None:
        """Every matching record's stored text is unknown: nothing was read. That is an outage (503
        ``storage_unavailable``), never an empty answer a caller reads as "no documents match", and never
        "Relevant records retrieved" over records with no passage."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {"_key": "rec1", "virtualRecordId": "vr1", "origin": "UPLOAD", "recordName": "Doc 1",
             "webUrl": "https://example.com/doc", "mimeType": "application/pdf"},
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {"score": 0.9, "content": "unknown", "citationType": "vectordb|document",
             "metadata": {"virtualRecordId": "vr1", "orgId": "o1", "isBlockGroup": True}},
        ])
        down = AsyncMock(side_effect=StorageLookupUnavailableError("down"))
        with patch("app.modules.retrieval.retrieval_service.get_record", new=down):
            result = await retrieval_service.search_with_filters(
                queries=["test"], user_id="u1", org_id="o1", knowledge_search=True,
            )
        down.assert_awaited()
        assert (result["status"], result["status_code"]) == (Status.STORAGE_UNAVAILABLE.value, 503)
        assert result["searchResults"] == []
        assert result.get("records", []) == []
        assert result["message"] == SEARCH_STORAGE_OUTAGE_MESSAGE
        assert "Relevant records retrieved" not in result["message"]
        assert result["searchIncomplete"] == SEARCH_STORAGE_UNAVAILABLE_MESSAGE
        assert result["searchDegraded"] is True
        assert result["storageIncomplete"] is True, "merges read storage loss from this flag, never from the wording"

    async def _knowledge_search_over_a_thread(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock,
        *, passages: int, hit: int | list[int] | dict[int, float] | None, group_index: int | None = None,
        filter_groups: dict | None = None,
    ) -> dict:
        """A match inside a long thread: the thread is expanded into every passage."""
        from app.models.blocks import GroupType

        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}

        mock_graph_provider.check_access = _admits({"vr1": "rec1"})
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "CONNECTOR",
                "recordName": "Thread", "webUrl": "https://example.com/t",
                "mimeType": "application/blocks",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "message 20", "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1", "isBlockGroup": False, "blockIndex": 20},
            }
        ])
        meta = {
            "virtualRecordId": "vr1", "orgId": "o1", "origin": "CONNECTOR",
            "recordName": "Thread", "recordId": "rec1", "mimeType": "application/blocks",
        }
        unit = {
            "block_type": GroupType.CONVERSATION.value,
            "score": 0.9,
            "content": ("", [
                {"score": 0.9, "content": f"message {i}", "block_index": i,
                 "citationType": "vectordb|document", "metadata": dict(meta)}
                for i in range(passages)
            ]),
        }
        if group_index is not None:
            unit["block_group_index"] = group_index
        if hit is not None:
            if isinstance(hit, int):
                hit = [hit]
            unit["hit_block_scores"] = hit if isinstance(hit, dict) else dict.fromkeys(hit, 0.9)

        async def fake_get_record(vid: str, vid_to_record: dict, *_args: object) -> None:
            vid_to_record[vid] = {"record_type": "MESSAGE"}

        with patch("app.modules.retrieval.retrieval_service.get_record",
                   new=AsyncMock(side_effect=fake_get_record)), \
             patch("app.modules.retrieval.retrieval_service.get_flattened_results",
                   new=AsyncMock(return_value=[unit])):
            return await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", limit=10, knowledge_search=True,
                filter_groups=filter_groups,
            )

    @pytest.mark.asyncio
    async def test_one_long_thread_cannot_fill_the_search_response(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock
    ) -> None:
        """A match in message 20 of a 40-message thread returned all 40 messages
        as separate hits. Now the thread keeps the matched message and its
        nearest neighbours, and the response says how many were left out."""
        result = await self._knowledge_search_over_a_thread(
            retrieval_service, mock_graph_provider, passages=40, hit=20
        )

        kept = [(hit["block_index"], hit["distanceFromMatch"]) for hit in result["searchResults"]]
        assert kept == [(18, 2), (19, 1), (20, 0), (21, 1)]
        assert result["omittedPassages"] == {"rec1": 36}

    @pytest.mark.asyncio
    async def test_each_passage_of_an_expanded_section_names_its_section(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock
    ) -> None:
        """Two sections of one record can share an RRF score, so the score cannot say
        which section a passage came from; the section's block group index can."""
        result = await self._knowledge_search_over_a_thread(
            retrieval_service, mock_graph_provider, passages=4, hit=2, group_index=7
        )

        assert [hit.get("block_group_index") for hit in result["searchResults"]] == [7, 7, 7, 7]

    @pytest.mark.asyncio
    async def test_the_search_apis_links_keep_to_a_connected_apps_limit(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock
    ) -> None:
        """The limit the request's filters carry reaches the links named on each record."""
        limit = {"apps": [], "recordGroups": [], "records": ["rec1"]}
        described = AsyncMock()
        with patch("app.modules.retrieval.retrieval_service.describe_search_records", new=described), \
             patch("app.modules.retrieval.retrieval_service.connection_sources_of", return_value=limit) as read:
            await self._knowledge_search_over_a_thread(retrieval_service, mock_graph_provider, passages=4, hit=2)

        described.assert_awaited_once()
        assert described.await_args.kwargs["connection_sources"] is limit
        assert read.call_args.args[0] == {}  # the search's own filter groups

    @pytest.mark.asyncio
    async def test_the_search_apis_links_keep_to_the_requests_people(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock,
    ) -> None:
        """Under a people filter the links named on a record keep to the scope the search itself computed:
        a record of the people stays, folders stay, another author's record is left out."""
        retrieval_service.publications = MagicMock(enabled=AsyncMock(return_value=False))
        mock_graph_provider.record_filter_indexes_ready = AsyncMock(return_value=True)
        mock_graph_provider.get_nodes_by_field_in = AsyncMock(return_value=[
            {"id": "other", "isFile": True, "mimeType": "text/plain"},
            {"id": "folder-1", "isFile": False, "mimeType": "application/vnd.folder"},
        ])
        mock_graph_provider.org_node_kinds = AsyncMock(side_effect=lambda org, ids: dict.fromkeys(ids, "records"))
        resolve = TestPeopleAndTypeFilters._people_scope({"vr1"})
        described = AsyncMock()
        with _engine_with(resolve, readable={"vr1": "rec1"}), \
             patch("app.modules.retrieval.retrieval_service.describe_search_records", new=described):
            await self._knowledge_search_over_a_thread(
                retrieval_service, mock_graph_provider, passages=4, hit=2, filter_groups={"people": _PEOPLE},
            )

        admit = described.await_args.kwargs["admit_ids"]
        assert await admit({"rec1", "other", "folder-1"}) == {"rec1", "folder-1"}

    @pytest.mark.asyncio
    async def test_the_search_apis_links_are_unchanged_without_people(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock,
    ) -> None:
        described = AsyncMock()
        with patch("app.modules.retrieval.retrieval_service.describe_search_records", new=described):
            await self._knowledge_search_over_a_thread(retrieval_service, mock_graph_provider, passages=4, hit=2)

        assert described.await_args.kwargs["admit_ids"] is None

    @pytest.mark.asyncio
    async def test_a_people_scope_that_holds_no_check_names_no_link(self) -> None:
        from app.exceptions.graph_db_exceptions import (
            PermissionVerificationUnavailableError,
        )
        from app.modules.retrieval.allowed_scope import Scope
        from app.modules.retrieval.retrieval_service import _links_admission

        admit = _links_admission({"people": _PEOPLE}, Scope(checked=None), MagicMock(), "o1")
        with pytest.raises(PermissionVerificationUnavailableError):
            await admit({"rec1"})
        assert _links_admission({"people": []}, Scope(checked=None), MagicMock(), "o1") is None
        assert _links_admission(None, Scope(checked=None), MagicMock(), "o1") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("people_filtered", "expected"), [(True, {"vr1": "rec1", "vr2": "rec2"}), (False, {"vr1": "rec1"})])
    async def test_the_links_check_holds_the_people_scope_not_the_entity_narrowed_one(
        self, people_filtered: bool, expected: dict[str, str],
    ) -> None:
        """``Scope.accessible`` is the people the request names, read by the user; ``Scope.checked`` is that narrowed
        again by entity and id filters. A link is judged by the first when the request carries people."""
        from app.modules.retrieval.allowed_scope import Scope
        from app.modules.retrieval.retrieval_service import _links_admission

        scope = Scope(
            checked={"vr1": "rec1"}, accessible={"vr1": "rec1", "vr2": "rec2"}, people_filtered=people_filtered,
        )
        base = "app.agents.actions.knowledge_graph.ops.turn_people"
        with patch(f"{base}.people_scope_of_checked", return_value="scope") as built, \
             patch(f"{base}.ids_by_people_scope", new=AsyncMock(return_value={"rec2"})):
            admit = _links_admission({"people": _PEOPLE}, scope, MagicMock(), "o1")
            assert await admit({"rec2"}) == {"rec2"}

        assert built.call_args.args[0] == expected

    @staticmethod
    def _graph_with_an_unindexed_link() -> MagicMock:
        """org o1's record "queued" (not indexed when the scope was read, by the person) and "other" (not by them)."""
        graph = MagicMock()
        graph.org_node_kinds = AsyncMock(side_effect=lambda org, ids: {i: "records" for i in ids if org == "o1"})
        graph.get_nodes_by_field_in = AsyncMock(side_effect=lambda _c, _f, ids, **_k: [
            {"id": i, "isFile": True, "mimeType": "text/html"} for i in ids
        ])
        graph.get_record_ids_matching = AsyncMock(side_effect=lambda ids, org, *, people: frozenset(
            i for i in ids if i == "queued" and org == "o1" and people == [{"userIds": ["u-dom"]}]
        ))
        return graph

    @pytest.mark.asyncio
    async def test_a_linked_record_not_indexed_yet_by_the_people_is_named(self) -> None:
        """A hit's link to a record of the person that was not indexed when the scope was read: named, as the
        knowledge tools admit it (asked about with the engine's own person refs); another author's stays out."""
        from app.modules.retrieval.allowed_scope import Scope
        from app.modules.retrieval.retrieval_service import _links_admission

        graph = self._graph_with_an_unindexed_link()
        scope = Scope(accessible={"vr1": "rec1"}, people_filtered=True, people_refs=({"userIds": ["u-dom"]},))
        admit = _links_admission({"people": _PEOPLE}, scope, graph, "o1")
        assert await admit({"rec1", "queued", "other"}) == {"rec1", "queued"}
        asked = graph.get_record_ids_matching.await_args
        assert sorted(asked.args[0]) == ["other", "queued"] and asked.args[1] == "o1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope_fields", [
        {"caller_checked": True, "people_refs": ({"userIds": ["u-dom"]},)},  # on a caller's behalf: the scope decides
        {"people_refs": None},  # no refs carried (a scope built before them): the scope decides
    ])
    async def test_a_linked_record_the_scope_misses_is_not_asked_about_without_refs_for_the_reader(
        self, scope_fields: dict,
    ) -> None:
        from app.modules.retrieval.allowed_scope import Scope
        from app.modules.retrieval.retrieval_service import _links_admission

        graph = self._graph_with_an_unindexed_link()
        scope = Scope(accessible={"vr1": "rec1"}, people_filtered=True, **scope_fields)
        admit = _links_admission({"people": _PEOPLE}, scope, graph, "o1")
        assert await admit({"rec1", "queued"}) == {"rec1"}
        graph.get_record_ids_matching.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_search_scope_carries_the_person_refs_it_matched(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock,
    ) -> None:
        retrieval_service.publications = MagicMock(enabled=AsyncMock(return_value=False))
        mock_graph_provider.record_filter_indexes_ready = AsyncMock(return_value=True)
        mock_graph_provider.org_node_kinds = AsyncMock(side_effect=lambda org, ids: dict.fromkeys(ids, "records"))
        mock_graph_provider.get_nodes_by_field_in = AsyncMock(return_value=[])
        mock_graph_provider.get_record_ids_matching = AsyncMock(return_value=frozenset({"queued"}))
        resolve = TestPeopleAndTypeFilters._people_scope({"vr1"})
        described = AsyncMock()
        with _engine_with(resolve, readable={"vr1": "rec1"}), \
             patch("app.modules.retrieval.retrieval_service.describe_search_records", new=described):
            await self._knowledge_search_over_a_thread(
                retrieval_service, mock_graph_provider, passages=4, hit=2, filter_groups={"people": _PEOPLE},
            )
        mock_graph_provider.get_nodes_by_field_in = AsyncMock(return_value=[
            {"id": "queued", "isFile": True, "mimeType": "text/html"},
        ])
        admit = described.await_args.kwargs["admit_ids"]
        assert await admit({"rec1", "queued"}) == {"rec1", "queued"}
        assert mock_graph_provider.get_record_ids_matching.await_args.kwargs["people"]

    @pytest.mark.asyncio
    async def test_search_api_records_carry_status_and_links(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock
    ) -> None:
        """An API caller gets each record's status and the records it links to,
        as the assistant does in its record headers, read for the asking user."""

        async def describe(
            records: list, graph: object, org_id: str, *, user_id: str, connection_sources: object = None,
            admit_ids: object = None,
        ) -> None:
            assert connection_sources is None  # the search carried no connection limit
            assert admit_ids is None  # and no people
            for record in records:
                record["statusSummary"] = f"seen by {user_id} in {org_id}"

        with patch(
            "app.modules.retrieval.retrieval_service.describe_search_records",
            new=AsyncMock(side_effect=describe),
        ) as described:
            result = await self._knowledge_search_over_a_thread(
                retrieval_service, mock_graph_provider, passages=4, hit=2
            )

        described.assert_awaited_once()
        assert described.await_args.args[1] is mock_graph_provider
        assert result["records"][0]["statusSummary"] == "seen by u1 in o1"

    @pytest.mark.asyncio
    async def test_every_matched_passage_of_a_section_is_kept_before_its_neighbours(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock
    ) -> None:
        """Two hits merged into one thread: both matched messages stay, and the
        rest of the record's share goes to their nearest neighbours."""
        result = await self._knowledge_search_over_a_thread(
            retrieval_service, mock_graph_provider, passages=40, hit=[5, 30]
        )

        kept = [(hit["block_index"], hit["distanceFromMatch"]) for hit in result["searchResults"]]
        assert kept == [(4, 1), (5, 0), (6, 1), (30, 0)]
        assert result["omittedPassages"] == {"rec1": 36}

    @pytest.mark.asyncio
    async def test_every_hit_on_a_record_goes_through_the_flattener(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock
    ) -> None:
        """Two hits on one 40-message thread, flattened for real. Only the first hit
        per record used to be flattened; the second came back raw, so its message
        could appear twice and the first hit's neighbours lost their place."""
        from app.models.blocks import BlockType, GroupType

        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}

        mock_graph_provider.check_access = _admits({"vr1": "rec1"})
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "CONNECTOR",
                "recordName": "Thread", "webUrl": "https://example.com/t",
                "mimeType": "application/blocks",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": score, "content": f"raw chunk {index}", "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1", "isBlockGroup": False, "blockIndex": index},
            }
            for index, score in ((5, 0.9), (30, 0.8))
        ])
        blob = {
            "virtual_record_id": "vr1", "id": "rec1", "org_id": "o1", "record_name": "Thread",
            "record_type": "MESSAGE", "origin": "CONNECTOR", "connector_name": "SLACK",
            "mime_type": "application/blocks", "weburl": "https://example.com/t",
            "block_containers": {
                "blocks": [
                    {"id": f"b{i}", "index": i, "type": BlockType.TEXT.value, "data": f"message {i}",
                     "citation_metadata": None, "parent_index": 0}
                    for i in range(40)
                ],
                "block_groups": [{
                    "index": 0, "type": GroupType.CONVERSATION.value, "data": "",
                    "children": [{"block_index": i} for i in range(40)],
                    "citation_metadata": None, "parent_index": None,
                }],
            },
        }

        async def fake_get_record(vid: str, vid_to_record: dict, *_args: object) -> None:
            vid_to_record[vid] = blob

        with patch("app.modules.retrieval.retrieval_service.get_record",
                   new=AsyncMock(side_effect=fake_get_record)):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", limit=10, knowledge_search=True,
            )

        assert [hit["block_index"] for hit in result["searchResults"]] == [4, 5, 6, 30]
        assert [hit["content"] for hit in result["searchResults"]] == [
            "message 4", "message 5", "message 6", "message 30",
        ]
        assert result["omittedPassages"] == {"rec1": 36}

    @pytest.mark.asyncio
    async def test_a_later_stronger_point_keeps_its_message_under_the_cap(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock
    ) -> None:
        """Messages 0-3 match at 0.5; message 30 matches at 0.3, then again at
        0.95 (a second point of the same long message). Cap 4 keeps 30."""
        from app.models.blocks import BlockType, GroupType

        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}

        mock_graph_provider.check_access = _admits({"vr1": "rec1"})
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "CONNECTOR",
                "recordName": "Thread", "webUrl": "https://example.com/t",
                "mimeType": "application/blocks",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": score, "content": f"chunk {index}", "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1", "isBlockGroup": False, "blockIndex": index},
            }
            for index, score in ((0, 0.5), (1, 0.5), (2, 0.5), (3, 0.5), (30, 0.3), (30, 0.95))
        ])
        blob = {
            "virtual_record_id": "vr1", "id": "rec1", "org_id": "o1", "record_name": "Thread",
            "record_type": "MESSAGE", "origin": "CONNECTOR", "connector_name": "SLACK",
            "mime_type": "application/blocks", "weburl": "https://example.com/t",
            "block_containers": {
                "blocks": [
                    {"id": f"b{i}", "index": i, "type": BlockType.TEXT.value, "data": f"message {i}",
                     "citation_metadata": None, "parent_index": 0}
                    for i in range(40)
                ],
                "block_groups": [{
                    "index": 0, "type": GroupType.CONVERSATION.value, "data": "",
                    "children": [{"block_index": i} for i in range(40)],
                    "citation_metadata": None, "parent_index": None,
                }],
            },
        }

        async def fake_get_record(vid: str, vid_to_record: dict, *_args: object) -> None:
            vid_to_record[vid] = blob

        with patch("app.modules.retrieval.retrieval_service.get_record",
                   new=AsyncMock(side_effect=fake_get_record)):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", limit=10, knowledge_search=True,
            )

        assert 30 in [hit["block_index"] for hit in result["searchResults"]]

    @pytest.mark.asyncio
    async def test_more_matches_than_the_cap_keep_the_best_hits_not_the_first(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock
    ) -> None:
        """Every child carries the section's best score, so matched passages
        tie on it. Their own hits' scores decide: the strong match on message
        30 stays, and the weakest early match goes."""
        result = await self._knowledge_search_over_a_thread(
            retrieval_service, mock_graph_provider, passages=40,
            hit={0: 0.2, 1: 0.25, 2: 0.3, 3: 0.35, 30: 0.95},
        )

        assert [hit["block_index"] for hit in result["searchResults"]] == [1, 2, 3, 30]
        assert result["omittedPassages"] == {"rec1": 36}

    @pytest.mark.asyncio
    async def test_a_section_hit_as_a_whole_keeps_its_first_passages(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock
    ) -> None:
        """No single passage matched, so the section keeps its reading order."""
        result = await self._knowledge_search_over_a_thread(
            retrieval_service, mock_graph_provider, passages=10, hit=None
        )

        assert [hit["block_index"] for hit in result["searchResults"]] == [0, 1, 2, 3]
        assert "distanceFromMatch" not in result["searchResults"][0]
        assert result["omittedPassages"] == {"rec1": 6}

    @pytest.mark.asyncio
    async def test_a_short_section_is_returned_whole_without_an_omitted_count(
        self, retrieval_service: RetrievalService, mock_graph_provider: MagicMock
    ) -> None:
        result = await self._knowledge_search_over_a_thread(
            retrieval_service, mock_graph_provider, passages=3, hit=1
        )

        assert [hit["block_index"] for hit in result["searchResults"]] == [0, 1, 2]
        assert "omittedPassages" not in result

    @pytest.mark.asyncio
    async def test_a_code_block_hit_is_not_unpacked_as_a_code_group(
        self, retrieval_service, mock_graph_provider, mock_blob_store
    ) -> None:
        """A block and a group can both be typed "code" (and "table"). A plain
        code block carries its text; only a group carries (summary, children).
        Unpacking the text as a pair answered 500 for the whole search."""
        from app.models.blocks import BlockType, GroupType

        assert BlockType.CODE.value == GroupType.CODE.value
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {"_key": "rec1", "virtualRecordId": "vr1", "origin": "github", "recordName": "main.py",
             "webUrl": "https://example.com/main.py", "mimeType": "text/x-python"},
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {"score": 0.9, "content": "def run(): ...", "citationType": "vectordb|document",
             "metadata": {"virtualRecordId": "vr1", "orgId": "o1", "isBlockGroup": True}},
        ])

        async def mock_get_record(vid, vid_to_record, blob_store, org_id, vtr_map) -> None:
            vid_to_record[vid] = {"recordName": "main.py", "blocks": []}

        metadata = {"virtualRecordId": "vr1", "orgId": "o1", "origin": "github",
                    "recordName": "main.py", "recordId": "rec1", "mimeType": "text/x-python"}
        mock_flattened = [
            {"block_type": BlockType.CODE.value, "score": 0.9, "content": "def run(): ...",
             "citationType": "vectordb|document", "metadata": metadata},
            {"block_type": GroupType.CODE.value, "content": ("", [
                {"score": 0.8, "content": "child of a code group", "citationType": "vectordb|document",
                 "metadata": metadata},
            ])},
        ]
        with patch("app.modules.retrieval.retrieval_service.get_record", new=AsyncMock(side_effect=mock_get_record)), \
             patch("app.modules.retrieval.retrieval_service.get_flattened_results", new=AsyncMock(return_value=mock_flattened)):
            result = await retrieval_service.search_with_filters(
                queries=["run"], user_id="u1", org_id="o1", knowledge_search=True,
            )
        assert result["status"] == "success"
        contents = [sr["content"] for sr in result["searchResults"]]
        assert "def run(): ..." in contents and "child of a code group" in contents

    @pytest.mark.asyncio
    async def test_knowledge_search_get_record_returns_none_skips(
        self, retrieval_service, mock_graph_provider, mock_blob_store
    ):
        """knowledge_search=True where get_record sets None for the record skips it."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "google_drive",
                "recordName": "Doc",
                "webUrl": "https://example.com/doc",
                "mimeType": "application/pdf",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "block group content",
                "citationType": "vectordb|document",
                "metadata": {
                    "virtualRecordId": "vr1",
                    "orgId": "o1",
                    "isBlockGroup": True,
                },
            }
        ])

        # get_record sets vid_to_record[vid] = None
        async def mock_get_record_none(vid, vid_to_record, blob_store, org_id, vtr_map):
            vid_to_record[vid] = None

        with patch("app.modules.retrieval.retrieval_service.get_record", new=AsyncMock(side_effect=mock_get_record_none)), \
             patch("app.modules.retrieval.retrieval_service.get_flattened_results", new=AsyncMock(return_value=[])):
            result = await retrieval_service.search_with_filters(
                queries=["test"], user_id="u1", org_id="o1",
                knowledge_search=True,
            )
        # The block group result was skipped (record was None), no regular results either
        # But records list is still returned, so we should get a response
        assert result["status"] == "success" or result["status_code"] == 200

    @pytest.mark.asyncio
    async def test_fetch_files_exception_returns_empty_map(
        self, retrieval_service, mock_graph_provider
    ):
        """When the batched file fetch raises, it's handled gracefully."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "google_drive",
                "recordName": "File.bin",
                "webUrl": "https://example.com/doc",
                "recordType": "FILE",
                # no mimeType - triggers file fetch
            }
        ]
        mock_graph_provider.get_nodes_by_field_in = AsyncMock(side_effect=Exception("db error"))
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "file content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        # Exception results are filtered out; result will lack mimeType so filtered out
        # from complete_results
        assert result["status"] in ("success", "empty_response")

    @pytest.mark.asyncio
    async def test_record_matched_by_many_chunks_is_fetched_once(
        self, retrieval_service, mock_graph_provider
    ):
        """The fetch list is appended per search result, so a record matched by
        several chunks used to cost one query per chunk."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "google_drive",
                "recordName": "File.bin",
                "webUrl": "https://example.com/doc",
                "recordType": "FILE",
                # no mimeType - triggers the file fetch
            }
        ]
        mock_graph_provider.get_nodes_by_field_in = AsyncMock(return_value=[
            {"id": "rec1", "webUrl": "https://example.com/f", "mimeType": "application/pdf"}
        ])
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9 - i / 100,
                "content": f"chunk {i}",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
            for i in range(5)
        ])

        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )

        assert result["status"] == "success"
        from app.config.constants.arangodb import CollectionNames
        mock_graph_provider.get_nodes_by_field_in.assert_called_once_with(
            CollectionNames.FILES.value, "id", ["rec1"]
        )

    @pytest.mark.asyncio
    async def test_no_returned_virtual_record_ids_returns_404(
        self, retrieval_service, mock_graph_provider
    ):
        """Search results with no valid virtualRecordId should return 404."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "content",
                "citationType": "vectordb|document",
                "metadata": {},  # no virtualRecordId
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status_code"] == 404


# ============================================================================
# Additional search_with_filters branch coverage
# ============================================================================

class TestSearchWithFiltersBranches:
    @pytest.mark.asyncio
    async def test_non_dict_result_skipped(
        self, retrieval_service, mock_graph_provider
    ):
        """Non-dict or None results in search_results are skipped (line 360-361)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "drive",
                "recordName": "Doc", "webUrl": "https://x.com", "mimeType": "text/plain",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            None,  # None result should be skipped
            "invalid",  # non-dict should be skipped
            {
                "score": 0.9, "content": "good content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            },
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == "success"
        assert len(result["searchResults"]) == 1

    @pytest.mark.asyncio
    async def test_result_without_metadata_skipped(
        self, retrieval_service, mock_graph_provider
    ):
        """Result with no metadata key is skipped (lines 362-364)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "drive",
                "recordName": "Doc", "webUrl": "https://x.com", "mimeType": "text/plain",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.8, "content": "no metadata",
                "citationType": "vectordb|document",
                # no "metadata" key
            },
            {
                "score": 0.9, "content": "with metadata",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            },
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == "success"
        assert len(result["searchResults"]) == 1

    @pytest.mark.asyncio
    async def test_a_point_without_metadata_is_normalised_then_dropped_silently(
        self, retrieval_service, mock_graph_provider, mock_vector_db_service, caplog
    ) -> None:
        """Through the real _run_searches: the point gains metadata ({"point_id"}),
        so no "no metadata" branch can see it; it has no record and is dropped,
        and no WARNING reports it; its content is never logged."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {"_key": "rec1", "virtualRecordId": "vr1", "origin": "drive", "recordName": "Doc", "mimeType": "text/plain"}
        ]
        dense = AsyncMock()
        dense.aembed_query = AsyncMock(return_value=[0.1])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        bare = MagicMock(id="p-bare", score=0.95, payload={"page_content": "content-sentinel"})
        good = MagicMock(id="p-good", score=0.9, payload={
            "page_content": "with metadata", "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
        })
        mock_vector_db_service.query_nearest_points.return_value = [[bare, good]]
        retrieval_service.logger = logging.getLogger("tests.retrieval")

        with caplog.at_level(logging.DEBUG, logger="tests.retrieval"):
            result = await retrieval_service.search_with_filters(queries=["test"], user_id="u1", org_id="o1")

        assert result["status"] == "success"
        assert [r["content"] for r in result["searchResults"]] == ["with metadata"]
        warned = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert not [r for r in warned if "metadata" in r.getMessage() or "results_skipped" in r.getMessage()]
        assert not [r for r in caplog.records if "sentinel" in r.getMessage()]

    @pytest.mark.asyncio
    async def test_virtual_id_not_in_record_map_goes_to_final(
        self, retrieval_service, mock_graph_provider
    ):
        """Result with virtual_id not in virtual_to_record_map goes to final_search_results (line 366->420)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1", "vr2": "rec2"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "drive",
                "recordName": "Doc", "webUrl": "https://x.com", "mimeType": "text/plain",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "known virtual",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            },
            {
                "score": 0.8, "content": "unknown virtual",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr_unknown", "orgId": "o1"},
            },
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_record_not_in_record_id_map_no_enrichment(
        self, retrieval_service, mock_graph_provider
    ):
        """When record_id_to_record_map doesn't have the record_id, no enrichment (line 371->420)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "drive",
                "recordName": "Doc", "webUrl": "https://x.com", "mimeType": "text/plain",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        # Return a mapping with a _key not in fetched records
        original = retrieval_service._create_virtual_to_record_mapping
        retrieval_service._create_virtual_to_record_mapping = lambda records, vids: {"vr1": {"_key": "rec_nonexistent"}}
        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        retrieval_service._create_virtual_to_record_mapping = original

    @pytest.mark.asyncio
    async def test_gmail_url_no_user_email(
        self, retrieval_service, mock_graph_provider
    ):
        """Gmail URL for a user with no email does not replace template (line 378->380 branch)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "gmail",
                "connectorName": "GMAIL", "connectorId": "app-gmail",
                "recordName": "Email", "mimeType": "text/html",
                "webUrl": "https://mail.google.com/mail?authuser={user.email}#inbox/1",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "email body",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        sr = result["searchResults"][0]
        assert "{user.email}" in sr["metadata"]["webUrl"]

    @pytest.mark.asyncio
    async def test_missing_mimetype_unknown_record_type_continues(
        self, retrieval_service, mock_graph_provider
    ):
        """Record with no mimeType and recordType neither FILE nor MAIL continues (line 390->393 fallthrough)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "web",
                "recordName": "Page", "recordType": "WEBPAGE",
                "webUrl": "https://example.com",
                # no mimeType
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "page content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        # No mimeType + recordType=WEBPAGE -> falls through both FILE/MAIL checks, continues

    @pytest.mark.asyncio
    async def test_missing_weburl_unknown_record_type_continues(
        self, retrieval_service, mock_graph_provider
    ):
        """Record with mimeType but no webUrl and recordType neither FILE nor MAIL (line 404->407 fallthrough)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "web",
                "recordName": "Page", "recordType": "WEBPAGE",
                "mimeType": "text/html",
                # no webUrl
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "page content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )

    @pytest.mark.asyncio
    async def test_knowledge_search_is_block_group_none_goes_to_final(
        self, retrieval_service, mock_graph_provider
    ):
        """knowledge_search=True but isBlockGroup is None — goes to final_search_results (line 412->420)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "drive",
                "recordName": "Doc", "webUrl": "https://x.com", "mimeType": "application/pdf",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "normal content",
                "citationType": "vectordb|document",
                "metadata": {
                    "virtualRecordId": "vr1", "orgId": "o1",
                    # no isBlockGroup key
                },
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1",
            knowledge_search=True,
        )
        assert result["status"] == "success"
        assert len(result["searchResults"]) == 1

    @pytest.mark.asyncio
    async def test_fetched_mail_gmail_url_no_user_email(
        self, retrieval_service, mock_graph_provider
    ):
        """Fetched mail with Gmail URL but user has no email (line 479->481 branch)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "gmail",
                "connectorName": "GMAIL WORKSPACE", "connectorId": "app-gmail-workspace",
                "recordName": "Mail Subject", "recordType": "MAIL",
                "webUrl": "https://example.com",
                # no mimeType to trigger fetch
            }
        ]
        mock_graph_provider.get_document.return_value = {
            "webUrl": "https://mail.google.com/mail?authuser={user.email}#inbox/456",
        }
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "mail content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )

    @pytest.mark.asyncio
    async def test_mimetype_with_no_extension(
        self, retrieval_service, mock_graph_provider
    ):
        """Record with mimeType that has no known extension (line 397->400 branch)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "drive",
                "recordName": "Unusual", "webUrl": "https://x.com",
                "mimeType": "application/x-unknown-custom-type",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == "success"
        sr = result["searchResults"][0]
        assert sr["metadata"]["mimeType"] == "application/x-unknown-custom-type"
        assert "extension" not in sr["metadata"]

    @pytest.mark.asyncio
    async def test_fallback_mimetype_no_extension(
        self, retrieval_service, mock_graph_provider
    ):
        """Fetched file with mimeType that has no known extension (line 489->492 branch)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "drive",
                "recordName": "File.bin", "recordType": "FILE",
                "webUrl": "https://x.com",
                # no mimeType to trigger fetch
            }
        ]
        mock_graph_provider.get_document.return_value = {
            "webUrl": "https://x.com/file",
            "mimeType": "application/x-unknown-type",
        }
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "file content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        # Should still work, just no extension set
        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_fetched_records_with_falsy_entry(
        self, retrieval_service, mock_graph_provider
    ):
        """Falsy entries in fetched_records are skipped in record_id_to_record_map (line 334->333)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        # Return list with a None entry and a valid entry
        mock_graph_provider.get_records_by_record_ids.return_value = [
            None,  # falsy entry
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "drive",
                "recordName": "Doc", "webUrl": "https://x.com", "mimeType": "text/plain",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        assert result["status"] == "success"

    @pytest.mark.asyncio
    async def test_result_to_record_map_record_not_found_skips(
        self, retrieval_service, mock_graph_provider
    ):
        """In result_to_record_map iteration, when record not in record_id_to_record_map, skip (line 465-466)."""
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1", "vr2": "rec2"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1", "virtualRecordId": "vr1", "origin": "drive",
                "recordName": "Doc", "recordType": "FILE",
                "webUrl": "https://x.com",
                # no mimeType to trigger fetch
            },
            {
                "_key": "rec2", "virtualRecordId": "vr2", "origin": "drive",
                "recordName": "Doc2", "webUrl": "https://x.com/2", "mimeType": "text/plain",
            }
        ]
        mock_graph_provider.get_document.return_value = {
            "webUrl": "https://x.com/file", "mimeType": "application/pdf",
        }
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9, "content": "file content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr1", "orgId": "o1"},
            },
            {
                "score": 0.85, "content": "doc2 content",
                "citationType": "vectordb|document",
                "metadata": {"virtualRecordId": "vr2", "orgId": "o1"},
            },
        ])

        # Override mapping so rec1 maps to a key not in record_id_to_record_map
        original = retrieval_service._create_virtual_to_record_mapping
        def custom_mapping(records, vids):
            mapping = original(records, vids)
            # Replace vr1's record with a nonexistent _key
            if "vr1" in mapping:
                mapping["vr1"] = {"_key": "rec_fake"}
            return mapping
        retrieval_service._create_virtual_to_record_mapping = custom_mapping
        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        retrieval_service._create_virtual_to_record_mapping = original


# ============================================================================
# search_with_filters time_range forwarding
# ============================================================================


class TestSearchWithFiltersTimeRange:
    @pytest.mark.asyncio
    async def test_no_time_range_passes_none(self, retrieval_service, mock_graph_provider):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {}
        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1"
        )
        passed = mock_graph_provider.get_accessible_virtual_record_ids.call_args.kwargs
        assert "time_range" in passed
        assert passed["time_range"] is None

    @pytest.mark.asyncio
    async def test_time_range_forwarded_to_graph_provider(
        self, retrieval_service, mock_graph_provider
    ):
        time_range = {
            "source_created_after_ms": 1778742000000,
            "source_created_before_ms": 1779346800000,
        }
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {}
        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1", time_range=time_range
        )
        assert (
            mock_graph_provider.get_accessible_virtual_record_ids.call_args.kwargs[
                "time_range"
            ]
            == time_range
        )

    @pytest.mark.asyncio
    async def test_only_after_bound_forwarded(self, retrieval_service, mock_graph_provider):
        time_range = {"source_created_after_ms": 1000}
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {}
        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1", time_range=time_range
        )
        assert (
            mock_graph_provider.get_accessible_virtual_record_ids.call_args.kwargs[
                "time_range"
            ]
            == time_range
        )

    @pytest.mark.asyncio
    async def test_only_before_bound_forwarded(self, retrieval_service, mock_graph_provider):
        time_range = {"source_created_before_ms": 2000}
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {}
        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1", time_range=time_range
        )
        assert (
            mock_graph_provider.get_accessible_virtual_record_ids.call_args.kwargs[
                "time_range"
            ]
            == time_range
        )

    @pytest.mark.asyncio
    async def test_time_range_does_not_pollute_filter_groups(
        self, retrieval_service, mock_graph_provider, mock_vector_db_service
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "google_drive",
                "recordName": "Doc",
                "mimeType": "text/plain",
                "orgId": "o1",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "hello",
                "citationType": "vectordb|document",
                "metadata": {
                    "virtualRecordId": "vr1",
                    "orgId": "o1",
                    "origin": "google_drive",
                    "recordName": "Doc",
                    "recordId": "rec1",
                    "mimeType": "text/plain",
                },
            }
        ])
        result = await retrieval_service.search_with_filters(
            queries=["test"],
            user_id="u1",
            org_id="o1",
            filter_groups={"kb": ["kb-123"]},
            time_range={"source_created_after_ms": 1000},
        )
        filters_passed = (
            mock_graph_provider.get_accessible_virtual_record_ids.call_args.kwargs["filters"]
        )
        assert "time_range" not in filters_passed
        assert result.get("appliedFilters") == {"kb": ["kb-123"], "kb_count": 1}


# ============================================================================
# search_with_filters strictScope key-casing
# ============================================================================


class TestSearchWithFiltersStrictScope:
    """`strictScope` is a control flag (see `ChatQuery.strictScope` in
    `chatbot.py`/`agent.py`), not a metadata filter key. The generic
    `key.lower()` normalization loop below would otherwise turn it into
    "strictscope" before it reaches `get_accessible_virtual_record_ids`,
    silently breaking `filters.get("strictScope")` in both graph providers
    and re-opening Scenario 3's "search everything" fallback for an
    empty project scope."""

    @pytest.mark.asyncio
    async def test_strict_scope_key_survives_unlowercased(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {}
        await retrieval_service.search_with_filters(
            queries=["test"],
            user_id="u1",
            org_id="o1",
            filter_groups={"apps": [], "kb": [], "strictScope": True},
        )
        filters_passed = (
            mock_graph_provider.get_accessible_virtual_record_ids.call_args.kwargs["filters"]
        )
        assert filters_passed.get("strictScope") is True
        assert "strictscope" not in filters_passed

    @pytest.mark.asyncio
    async def test_other_keys_still_lowercased_alongside_strict_scope(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {}
        await retrieval_service.search_with_filters(
            queries=["test"],
            user_id="u1",
            org_id="o1",
            filter_groups={"Departments": ["eng"], "strictScope": True},
        )
        filters_passed = (
            mock_graph_provider.get_accessible_virtual_record_ids.call_args.kwargs["filters"]
        )
        assert filters_passed.get("departments") == ["eng"]
        assert filters_passed.get("strictScope") is True

    @pytest.mark.asyncio
    async def test_absent_strict_scope_key_is_not_introduced(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {}
        await retrieval_service.search_with_filters(
            queries=["test"], user_id="u1", org_id="o1", filter_groups={"kb": ["kb-1"]},
        )
        filters_passed = (
            mock_graph_provider.get_accessible_virtual_record_ids.call_args.kwargs["filters"]
        )
        assert "strictScope" not in filters_passed


# ============================================================================
# search_with_filters — flattening group-shaped hits
#
# These run the real get_flattened_results so the hit reaches the retrieval
# service in exactly the shape the search route sees. Only the record fetch is
# stubbed.
# ============================================================================


def _block_record(vid: str, blocks: list[dict], block_groups: list[dict]) -> dict:
    return {
        "id": "rec1",
        "virtual_record_id": vid,
        "org_id": "o1",
        "record_name": "Doc",
        "origin": "CONNECTOR",
        "mime_type": "text/plain",
        "block_containers": {"blocks": blocks, "block_groups": block_groups},
    }


class TestSearchWithFiltersGroupFlattening:
    async def _search(
        self, retrieval_service, mock_graph_provider, record: dict, block_index: int
    ) -> dict:
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
        mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "u@t.com"}
        mock_graph_provider.get_records_by_record_ids.return_value = [
            {
                "_key": "rec1",
                "virtualRecordId": "vr1",
                "origin": "CONNECTOR",
                "recordName": "Doc",
                "webUrl": "https://example.com/doc",
                "mimeType": "text/plain",
            }
        ]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[
            {
                "score": 0.9,
                "content": "hit",
                "citationType": "vectordb|document",
                "metadata": {
                    "virtualRecordId": "vr1",
                    "orgId": "o1",
                    "isBlockGroup": False,
                    "blockIndex": block_index,
                    "origin": "CONNECTOR",
                    "recordName": "Doc",
                    "recordId": "rec1",
                    "mimeType": "text/plain",
                },
            }
        ])

        async def fake_get_record(vid, vid_to_record, blob_store, org_id, vtr_map) -> None:
            vid_to_record[vid] = record

        with patch(
            "app.modules.retrieval.retrieval_service.get_record",
            new=AsyncMock(side_effect=fake_get_record),
        ):
            return await retrieval_service.search_with_filters(
                queries=["test"], user_id="u1", org_id="o1", knowledge_search=True,
            )

    @pytest.mark.asyncio
    async def test_top_level_code_block_is_returned_as_a_leaf(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        """A top-level code block is labelled "code" like a code group, but its
        content is the source string. Unpacking it as (summary, children) raised
        "too many values to unpack" and failed the whole search."""
        source = "def handler(event):\n    return process(event)\n"
        record = _block_record(
            "vr1",
            blocks=[{"index": 0, "type": "code", "data": {"text": source}, "parent_index": None}],
            block_groups=[],
        )

        result = await self._search(retrieval_service, mock_graph_provider, record, 0)

        assert result["status"] == "success", result.get("message")
        assert [r["content"] for r in result["searchResults"]] == [source]

    @pytest.mark.asyncio
    async def test_slack_conversation_group_is_flattened_to_its_messages(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        """A Slack thread is a "conversation" group. Left unflattened, its
        (summary, children) tuple reached the Node citation store, which failed
        the search with "Cast to string failed"."""
        record = _block_record(
            "vr1",
            blocks=[
                {"index": 0, "type": "text", "data": "Is the deploy blocked?", "parent_index": 0},
                {"index": 1, "type": "text", "data": "Yes, on the migration.", "parent_index": 0},
            ],
            block_groups=[
                {
                    "index": 0,
                    "type": "conversation",
                    "children": [{"block_index": 0}, {"block_index": 1}],
                }
            ],
        )

        result = await self._search(retrieval_service, mock_graph_provider, record, 0)

        assert result["status"] == "success", result.get("message")
        contents = [r["content"] for r in result["searchResults"]]
        assert all(isinstance(c, str) for c in contents), contents
        assert sorted(contents) == ["Is the deploy blocked?", "Yes, on the migration."]

    @pytest.mark.asyncio
    async def test_code_group_is_still_flattened_to_its_members(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        record = _block_record(
            "vr1",
            blocks=[
                {"index": 0, "type": "code", "data": {"text": "def a(): pass"}, "parent_index": 0},
                {"index": 1, "type": "code", "data": {"text": "def b(): pass"}, "parent_index": 0},
            ],
            block_groups=[
                {
                    "index": 0,
                    "type": "code",
                    "children": [{"block_index": 0}, {"block_index": 1}],
                }
            ],
        )

        result = await self._search(retrieval_service, mock_graph_provider, record, 0)

        assert result["status"] == "success", result.get("message")
        contents = [r["content"] for r in result["searchResults"]]
        assert sorted(contents) == ["def a(): pass", "def b(): pass"]


# ============================================================================
# query instruction
# ============================================================================

@pytest.mark.asyncio
async def test_retrieval_embeds_instructed_query_only_for_bge(retrieval_service, monkeypatch):
    monkeypatch.setenv("EMBEDDING_QUERY_INSTRUCTION", "true")
    for model, expected in [("BAAI/bge-large-en-v1.5", "Represent this sentence for searching relevant passages: hi"), ("text-embedding-3-small", "hi")]:
        emb = MagicMock()
        emb.model = model
        emb.aembed_query = AsyncMock(return_value=[0.0])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=emb)
        retrieval_service._ensure_sparse_embedder = AsyncMock(return_value=None)
        retrieval_service._run_searches = AsyncMock(return_value=[])
        retrieval_service._cached_embedding_is_local = True
        await retrieval_service._execute_parallel_searches(["hi"], None, 5, "org")
        emb.aembed_query.assert_awaited_once_with(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "error_class"),
    [(lambda: openai_error(401), "misconfigured"), (lambda: httpx_error(400), "bad_request")],
    ids=["openai-401", "httpx-400"],
)
async def test_a_refused_query_embedding_is_one_text_free_line(
    retrieval_service, mock_graph_provider, caplog, error, error_class,
) -> None:
    """The search's catch-all also catches a refused query embedding, whose text is the provider's body."""
    caplog.set_level(logging.DEBUG)
    mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
    retrieval_service.logger = logging.getLogger("f24b.retrieval")
    retrieval_service._execute_parallel_searches = AsyncMock(side_effect=error())

    result = await retrieval_service.search_with_filters(queries=["test"], user_id="u1", org_id="o1")

    assert (result["status"], result["message"]) == (Status.ERROR.value, "Unexpected server error during search.")
    level = logging.ERROR if error_class == "misconfigured" else logging.WARNING
    failure_line(caplog.records, "search.failed", error_class, level, *SENTINELS)
    assert_text_free(caplog.records, *SENTINELS)


# ============================================================================
# people and type filters (filters.people, filters.types)
# ============================================================================

_ACCESSIBLE = {"vr1": "rec1", "vr2": "rec2", "vr3": "rec3"}
_PEOPLE = [{"roles": ["author"], "emails": ["priya@example.com"]}]


@contextlib.contextmanager
def _engine_with(resolve: AsyncMock, readable: dict[str, str] | None = None) -> Iterator[list[dict[str, Any]]]:
    """A people search through the record-filter engine (the only path under people), with the engine replaced by its
    contract: ``resolve`` stands for the people lookup (``resolve_people_refs``: its kwargs are what the search asked,
    its error what the lookup raises); the engine answers the readable matches, ``resolve.vids`` ∩ ``readable``, or too
    broad when ``resolve.error`` is set. Yields the engine inputs the search built."""
    from app.modules.retrieval import retrieval_service as rs
    from app.modules.retrieval.record_filter.engine import RecordFilterTooBroad

    readable = dict(_ACCESSIBLE) if readable is None else readable
    inputs: list[dict[str, Any]] = []

    async def engine_input(_graph: Any, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
        inputs.append(kw)
        return kw

    class FakeEngine:
        def __init__(self, _graph: Any, inp: dict[str, Any], **_k: Any) -> None:  # noqa: ANN401
            self.inp = inp

        async def run(self) -> dict[str, str]:
            if getattr(resolve, "error", None):
                raise RecordFilterTooBroad()
            vids = getattr(resolve, "vids", None) or frozenset()
            bound = self.inp.get("caller_copies")
            return {v: r for v, r in readable.items() if v in vids and (bound is None or r in bound)}

    with patch.object(rs, "resolve_people_refs", resolve), patch.object(rs, "engine_input", engine_input), \
            patch.object(rs, "Engine", FakeEngine):
        yield inputs


class TestPeopleAndTypeFilters:
    """``filters.people`` narrows the vector search to an allow-list of the caller's readable records;
    ``filters.types`` reaches the graph as structured conditions, never as a metadata term."""

    @pytest.fixture(autouse=True)
    def _setup(self, retrieval_service, mock_graph_provider) -> None:
        retrieval_service.publications = MagicMock(enabled=AsyncMock(return_value=False))
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = dict(_ACCESSIBLE)
        # Every enumerated record is readable here: the reader check keeps the whole map.
        mock_graph_provider.check_access = _admits(dict(_ACCESSIBLE))
        # Containers the graph would serve: a search without people or types takes them.
        from app.services.graph_db.interface.graph_db_provider import (
            AccessibleContainers,
        )

        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=AccessibleContainers(app_ids=frozenset({"app-1"}), scope_connector_ids=frozenset({"app-1"}))
        )
        mock_graph_provider.record_filter_indexes_ready = AsyncMock(return_value=True)

    @staticmethod
    def _people_scope(vids, error=None) -> AsyncMock:
        """The people lookup for ``_engine_with``: one person ref; the engine then matches ``vids`` (too broad with
        ``error``)."""
        resolve = AsyncMock(return_value=[{"userIds": ["u-priya"], "personIds": [], "outTypes": ["AUTHOR"], "inTypes": []}])
        resolve.vids = frozenset(vids or ())
        resolve.error = error
        return resolve

    @staticmethod
    def _vector_ids(mock_vector_db_service) -> list[str]:
        must = mock_vector_db_service.filter_collection.await_args.kwargs["must"]
        return must["virtualRecordId"]

    @pytest.mark.asyncio
    async def test_people_scope_narrows_vector_filter(self, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:
        resolve = self._people_scope({"vr2", "vr-unreadable"})
        with _engine_with(resolve):
            await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", filter_groups={"people": _PEOPLE, "apps": ["app-1"]},
            )

        # the allow-list is cut to what the caller reads: an id the scope names outside it never reaches the vector query
        assert self._vector_ids(mock_vector_db_service) == ["vr2"]
        assert mock_vector_db_service.filter_collection.await_args.kwargs["must"]["orgId"] == "o1"
        kwargs = resolve.await_args.kwargs
        assert kwargs["org_id"] == "o1"
        assert kwargs["user_id"] == "u1"
        assert kwargs["clauses"] == _PEOPLE
        assert kwargs["clauses"] == _PEOPLE
        retrieval_service._execute_parallel_searches.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_people_self_is_the_token_user_not_the_user_searched_as(self, retrieval_service, mock_vector_db_service) -> None:
        """A service-account agent searches as its creator (``user_id``); ``self`` still names the caller."""
        resolve = self._people_scope({"vr1"})
        with _engine_with(resolve):
            await retrieval_service.search_with_filters(
                queries=["q"], user_id="creator", org_id="o1", caller_user_id="caller", filter_groups={"people": _PEOPLE},
            )
        assert resolve.await_args.kwargs["user_id"] == "caller"

    @pytest.mark.usefixtures("container_filter_on")
    @pytest.mark.asyncio
    @pytest.mark.parametrize("narrowing", [{"people": _PEOPLE}, {"people": []}], ids=["people", "people-empty"])
    async def test_people_forces_record_id_path(self, retrieval_service, mock_graph_provider, mock_vector_db_service, narrowing) -> None:
        """TS-RET-05: no container expresses a person, even when the only other filter is ``apps``. A people filter takes
        the record-filter engine; an empty people list names no one and keeps the record-id path."""
        resolve = self._people_scope({"vr1"})
        with _engine_with(resolve) as inputs:
            await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", filter_groups={"apps": ["app-1"], **narrowing},
            )
        mock_graph_provider.get_accessible_containers.assert_not_called()
        if narrowing["people"]:
            assert len(inputs) == 1
            mock_graph_provider.get_accessible_virtual_record_ids.assert_not_called()
        else:
            assert inputs == []
            mock_graph_provider.get_accessible_virtual_record_ids.assert_awaited()

    @pytest.mark.usefixtures("container_filter_on")
    @pytest.mark.asyncio
    async def test_without_people_the_containers_still_serve(self, retrieval_service, mock_graph_provider) -> None:
        """The control for the test above: the same request without them takes the container path."""
        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", filter_groups={"apps": ["app-1"]},
        )
        mock_graph_provider.get_accessible_containers.assert_awaited()

    def test_unsupported_container_filters_names_people(self) -> None:
        from app.services.graph_db.interface.graph_db_provider import (
            _unsupported_container_filters,
        )

        assert _unsupported_container_filters({"apps": ["a"]}, None) is None
        assert _unsupported_container_filters({"apps": ["a"], "people": _PEOPLE}, None) == "unsupported_filters:people"
        # an empty people list still asks for the record-level scope, never "no filter"
        assert _unsupported_container_filters({"apps": ["a"], "people": []}, None) == "unsupported_filters:people"
        reason = _unsupported_container_filters({"people": _PEOPLE}, None)
        assert "priya" not in reason

    @pytest.mark.asyncio
    async def test_empty_allow_list_is_no_results_not_unfiltered(self, retrieval_service, mock_vector_db_service) -> None:
        """TS-RET-04: nobody matching is the normal "no results", and no vector query runs (an empty id list would
        be dropped by the store and leave an org-wide search)."""
        resolve = self._people_scope(set())
        with _engine_with(resolve):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", filter_groups={"people": _PEOPLE},
            )
        assert result["status"] == Status.EMPTY_RESPONSE.value
        assert result["searchResults"] == []
        retrieval_service._execute_parallel_searches.assert_not_called()
        mock_vector_db_service.filter_collection.assert_not_called()

    @pytest.mark.asyncio
    async def test_people_and_entity_filters_intersect(self, retrieval_service, mock_vector_db_service) -> None:
        """TS-RET-11: each narrows the other; neither widens."""
        resolve = self._people_scope({"vr2", "vr3"})
        retrieval_service._entity_filter_virtual_ids = AsyncMock(return_value=(["vr1", "vr2"], None))
        with _engine_with(resolve):
            await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1",
                filter_groups={"people": _PEOPLE, "entityFilters": {"kinds": ["person"]}},
            )
        assert self._vector_ids(mock_vector_db_service) == ["vr2"]

        mock_vector_db_service.filter_collection.reset_mock()
        retrieval_service._execute_parallel_searches.reset_mock()
        retrieval_service._entity_filter_virtual_ids = AsyncMock(return_value=(["vr1"], None))
        with _engine_with(resolve):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1",
                filter_groups={"people": _PEOPLE, "entityFilters": {"kinds": ["person"]}},
            )
        assert result["status"] == Status.EMPTY_RESPONSE.value
        retrieval_service._execute_parallel_searches.assert_not_called()
        mock_vector_db_service.filter_collection.assert_not_called()

    @pytest.mark.asyncio
    async def test_people_narrow_the_ids_a_tool_already_scoped(self, retrieval_service, mock_vector_db_service) -> None:
        resolve = self._people_scope({"vr2", "vr3"})
        with _engine_with(resolve):
            await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", filter_groups={"people": _PEOPLE},
                virtual_record_ids_from_tool=["vr3", "vr1"],
            )
        assert self._vector_ids(mock_vector_db_service) == ["vr3"]

    @pytest.mark.asyncio
    async def test_too_broad_people_filter_is_refused_not_cut(self, retrieval_service) -> None:
        from app.modules.retrieval.entity_filters import TOO_BROAD_MESSAGE

        resolve = self._people_scope(None, error=TOO_BROAD_MESSAGE)
        with _engine_with(resolve):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", filter_groups={"people": _PEOPLE},
            )
        assert result["status"] == Status.INVALID_FILTER.value
        assert result["message"] == TOO_BROAD_MESSAGE
        retrieval_service._execute_parallel_searches.assert_not_called()

    @pytest.mark.asyncio
    async def test_people_filter_outage_is_reported_not_read_as_no_match(self, retrieval_service) -> None:
        from app.exceptions.graph_db_exceptions import (
            PermissionVerificationUnavailableError,
        )

        resolve = AsyncMock(side_effect=PermissionVerificationUnavailableError())
        with _engine_with(resolve):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", filter_groups={"people": _PEOPLE},
            )
        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert result["message"] == PERMISSION_CHECK_UNAVAILABLE_MESSAGE
        retrieval_service._execute_parallel_searches.assert_not_called()

    @pytest.mark.asyncio
    async def test_malformed_people_filter_is_the_callers_error_and_not_echoed(self, retrieval_service) -> None:
        resolve = AsyncMock(side_effect=ValueError("people clause 0 needs a non-empty list of roles"))
        with _engine_with(resolve):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1",
                filter_groups={"people": [{"roles": [], "emails": ["priya@example.com"]}]},
            )
        assert result["status"] == Status.INVALID_FILTER.value
        assert "priya" not in result["message"]
        retrieval_service._execute_parallel_searches.assert_not_called()

    @pytest.mark.asyncio
    async def test_people_filter_runs_with_the_token_org_bound(self, retrieval_service) -> None:
        """On PostgreSQL every read is scoped to the bound org; a lookup under no org, or another one, would answer
        empty or raise."""
        from app.core import org_context

        seen: list[str | None] = []

        async def resolve(*_args, **_kwargs) -> object:
            seen.append(org_context.bound_org_id())
            return [{"userIds": ["u-priya"], "personIds": [], "outTypes": ["AUTHORED_BY"], "inTypes": []}]

        with _engine_with(AsyncMock(side_effect=resolve)):
            await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", filter_groups={"people": _PEOPLE},
            )
            with org_context.for_org("o1", job="test"):
                await retrieval_service.search_with_filters(
                    queries=["q"], user_id="u1", org_id="o1", filter_groups={"people": _PEOPLE},
                )
        assert seen == ["o1", "o1"]

    @pytest.mark.asyncio
    async def test_people_filter_refuses_another_bound_org(self, retrieval_service) -> None:
        from app.core import org_context

        resolve = self._people_scope({"vr1"})
        with _engine_with(resolve), \
                org_context.for_org("o-other", job="test"):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", filter_groups={"people": _PEOPLE},
            )
        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        resolve.assert_not_called()
        retrieval_service._execute_parallel_searches.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_search_without_types_passes_no_conditions(self, retrieval_service, mock_graph_provider) -> None:
        from app.services.graph_db.interface.graph_db_provider import (
            AccessibleContainers,
        )

        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=AccessibleContainers(fallback_reason="test"))
        await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", filter_groups={"apps": ["app-1"]})
        assert "type_conditions" not in mock_graph_provider.get_accessible_virtual_record_ids.await_args.kwargs

    @pytest.mark.asyncio
    async def test_people_or_types_admit_nothing_published(self, retrieval_service, mock_graph_provider) -> None:
        """A publication admits a container, and no container carries a person: such a search admits
        nothing published (narrower, never wider)."""
        published_map = AsyncMock(return_value={"vr-pub": ("rec-pub", MagicMock(mode="full"))})
        retrieval_service.publications = MagicMock(
            enabled=AsyncMock(return_value=True), principal=AsyncMock(return_value=MagicMock()), published_map=published_map,
        )
        resolve = self._people_scope({"vr1"})
        for narrowing in ({"people": _PEOPLE}, {"people": []}):
            with _engine_with(resolve):
                await retrieval_service.search_with_filters(
                    queries=["q"], user_id="u1", org_id="o1", filter_groups=narrowing,
                )
        published_map.assert_not_called()

    @pytest.mark.asyncio
    async def test_dates_alone_admit_published_records_as_on_main(
        self, retrieval_service, mock_graph_provider, mock_vector_db_service,
    ) -> None:
        """The search API's date bounds are not a record-level filter: a dated search reads the publications under
        the same dates and admits what they disclose, as main 21276b2901 does. Only people make a search admit
        nothing published."""
        dates = {"source_updated_after_ms": 1_700_000_000_000}
        published_map = AsyncMock(return_value={"vr-pub": ("rec-pub", MagicMock(mode="full"))})
        retrieval_service.publications = MagicMock(
            enabled=AsyncMock(return_value=True), principal=AsyncMock(return_value=MagicMock()), published_map=published_map,
        )
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={"vr-own": "rec-own"})
        mock_graph_provider.check_access = _admits({"vr-own": "rec-own", "vr-pub": "rec-pub"})
        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", filter_groups={}, time_range=dates,
        )
        published_map.assert_awaited_once()
        assert published_map.await_args.args[2] == dates
        searched = {v for c in mock_vector_db_service.filter_collection.await_args_list
                    for v in (c.kwargs["must"].get("virtualRecordId") or [])}
        assert searched == {"vr-own", "vr-pub"}

    @pytest.mark.asyncio
    async def test_cache_key_differs_with_people(self, retrieval_service) -> None:
        """TS-RET-14, TS-ISO-10. No search result is cached. The caches on the search's path never serve a people
        search from an unfiltered or another user's entry: the narrow-access route memo (keyed by org, user and
        scope) is neither read nor written for one, and the people allow-list is resolved per search, never cached."""
        from app.modules.retrieval import retrieval_service as mod

        asked: list[tuple] = []
        real = mod.narrow_access_memo.is_narrow
        resolve = self._people_scope({"vr1"})
        with patch.object(mod.narrow_access_memo, "is_narrow", side_effect=lambda key, now=None: asked.append(key) or real(key, now)), \
                patch.object(mod.narrow_access_memo, "mark") as mark, \
                _engine_with(resolve):
            # a scope remembered as narrow for the unfiltered search changes nothing for the filtered ones
            mod.narrow_access_memo.clear()
            for narrowing in ({"people": _PEOPLE}, {"people": []}):
                await retrieval_service.search_with_filters(
                    queries=["q"], user_id="u1", org_id="o1", filter_groups={**narrowing, "apps": ["app-1"]},
                )
            assert asked == []
            mark.assert_not_called()
            # the control: a plain search reads the memo under (org, user, scope)
            await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", filter_groups={"apps": ["app-1"]},
            )
            assert asked == [mod.narrow_access_memo.key("o1", "u1", {"apps": ["app-1"]})]

            # the allow-list is never served from an earlier search: each search, user and org asks again
            for user, org in (("u1", "o1"), ("u1", "o1"), ("u2", "o1"), ("u1", "o2")):
                await retrieval_service.search_with_filters(
                    queries=["q"], user_id=user, org_id=org, filter_groups={"people": _PEOPLE},
                )
        assert [(c.kwargs["user_id"], c.kwargs["org_id"]) for c in resolve.await_args_list] == [
            # the first from the loop above (an empty people list names no one: no lookup), then the four searches here
            ("u1", "o1"), ("u1", "o1"), ("u1", "o1"), ("u2", "o1"), ("u1", "o2")]

    @pytest.mark.asyncio
    async def test_a_search_with_no_types_and_nothing_readable_keeps_its_message(self, retrieval_service, mock_graph_provider) -> None:
        mock_graph_provider.get_accessible_virtual_record_ids.return_value = {}
        result = await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", filter_groups={"departments": ["x"]})
        assert result["message"] == ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("user_id", "org_id"), [("", "o1"), ("u1", "")], ids=["no-user", "no-org"])
    async def test_people_filter_without_a_token_user_or_org_is_unavailable(self, retrieval_service, user_id, org_id) -> None:
        resolve = self._people_scope({"vr1"})
        with _engine_with(resolve):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id=user_id, org_id=org_id, filter_groups={"people": _PEOPLE},
            )
        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        resolve.assert_not_called()
        retrieval_service._execute_parallel_searches.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("people", [[{"roles": ["author"], "ids": {"a"}}], {}, "", [{"roles": ["boss"], "self": True}]],
                             ids=["set-ids", "dict", "string", "unknown-role"])
    async def test_a_malformed_people_value_is_invalid_not_a_server_error(self, retrieval_service, people) -> None:
        """Through the real resolver: a shape that is not a clause list is the caller's error, before any query."""
        result = await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", filter_groups={"people": people},
        )
        assert result["status"] == Status.INVALID_FILTER.value
        assert "boss" not in result["message"]
        retrieval_service._execute_parallel_searches.assert_not_called()

