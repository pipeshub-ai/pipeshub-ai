"""A collection takes vectors of one embedding model: another model's write is refused, another model's search errors."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from app.services.vector_db.collection_manifest import ManagedCollection
from app.services.vector_db.embedder_fingerprint import (
    EmbedderMismatchError,
    same_embedder,
)
from app.services.vector_db.models import VectorCollectionInfo
from app.services.vector_db.strategy import QueryContext, RecordContext
from tests.unit.services.vector_db.test_collection_registry import (
    _make_registry,
    _make_vdb,
)

LARGE = "BAAI/bge-large-en-v1.5"
M3 = "BAAI/bge-m3"


@pytest.fixture(autouse=True)
def _cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cloud mode unless a test says otherwise: a Private floor inherited from the shell changes how an unnamed index is read."""
    monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)


def test_names_of_one_model_match_whoever_serves_it() -> None:
    assert same_embedder(M3, "bge-m3")
    assert not same_embedder(LARGE, M3)
    # An entry written before models were recorded is named by its next writer.
    assert same_embedder(None, M3)


async def test_on_a_private_floor_an_unnamed_index_holds_the_default_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    assert same_embedder(None, LARGE) and not same_embedder(None, M3)
    registry = await _registry_holding(None, points=500)
    with pytest.raises(EmbedderMismatchError):
        await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model=M3), 1024)


async def _registry_holding(model: str | None, points: int):  # noqa: ANN202
    vdb = _make_vdb(exists=True, dimension=1024)
    vdb.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(
        name="records", exists=True, dense_dimension=1024, points_count=points,
    ))
    registry = _make_registry(vector_db_service=vdb)
    await registry.manifest_store.record(ManagedCollection(
        name="records", collection_type="records", embedding_dimension=1024, strategy_name="single", embedding_model=model,
    ))
    return registry


class TestWrites:
    async def test_another_models_write_into_a_collection_with_points_is_refused(self) -> None:
        registry = await _registry_holding(LARGE, points=500)
        with pytest.raises(EmbedderMismatchError):
            await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model=M3), 1024)
        assert (await registry.manifest_store.get("records", fresh=True)).embedding_model == LARGE

    async def test_the_same_model_writes(self) -> None:
        registry = await _registry_holding(M3, points=500)
        await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model="bge-m3"), 1024)

    @pytest.mark.parametrize(("model", "points"), [(LARGE, 0), (None, 500)], ids=["empty collection", "unnamed entry"])
    async def test_an_empty_collection_or_an_unnamed_entry_takes_the_new_model(self, model, points) -> None:
        registry = await _registry_holding(model, points=points)
        await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model=M3), 1024)
        assert (await registry.manifest_store.get("records", fresh=True)).embedding_model == M3


class TestSearches:
    async def test_a_search_with_another_model_is_refused(self) -> None:
        registry = await _registry_holding(LARGE, points=500)
        with pytest.raises(EmbedderMismatchError):
            await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=M3))

    async def test_a_search_with_the_collections_model_runs(self) -> None:
        registry = await _registry_holding(M3, points=500)
        assert await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=M3)) == ["records"]

    async def test_the_other_direction_is_refused_too(self) -> None:
        registry = await _registry_holding(M3, points=500)
        with pytest.raises(EmbedderMismatchError):
            await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=LARGE))


async def test_the_search_answers_an_explicit_error_never_an_empty_result() -> None:
    from tests.unit.modules.retrieval.test_evidence_permission_order import _points
    from tests.unit.modules.retrieval.test_narrow_access_fallback import (
        ORG,
        _Access,
        _FakeStore,
        _graph,
        _service,
    )

    readable = {f"r{i}" for i in range(5)}
    service = _service(_FakeStore(_points(5, 0)), _graph(_Access(readable, readable)))
    service.collection_registry.resolve_for_query = AsyncMock(side_effect=EmbedderMismatchError("records"))
    response = await service.search_with_filters(["q"], "alice", ORG, limit=5)
    assert response["status"] == "SEARCH_INDEX_UNAVAILABLE" or response["status_code"] >= 500
    assert response.get("searchResults", []) == []
    assert "different embedding model" in response["message"]


def _down_for(registry, reads: int) -> None:
    """The configuration store fails the next ``reads`` reads, then answers again."""
    get_config = registry.manifest_store.config_service.get_config.side_effect
    left = [reads]

    async def flaky(key, default=None, raise_on_error=False, use_cache=False):  # noqa: ANN202
        if left[0] > 0:
            left[0] -= 1
            if raise_on_error:
                raise RuntimeError("KV store unreachable")
            return default
        return await get_config(key, default, raise_on_error, use_cache)

    registry.manifest_store.config_service.get_config.side_effect = flaky
    registry.manifest_store._cache = None  # the manifest is read again, not served from the writer's cache


class TestSearchManifestOutage:
    """On a Private floor an unnamed index counts as the default model, so a manifest that failed to read must not pass
    for one that names no model."""

    @pytest.fixture(autouse=True)
    def _private(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")

    async def test_a_failed_read_does_not_accept_another_models_search(self) -> None:
        registry = await _registry_holding(M3, points=500)
        _down_for(registry, 1)
        with pytest.raises(RuntimeError):
            await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=LARGE))
        with pytest.raises(EmbedderMismatchError):  # the store is back: the next search reads the model again
            await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=LARGE))

    async def test_a_failed_lenient_read_is_not_cached_as_an_empty_manifest(self) -> None:
        registry = await _registry_holding(M3, points=500)
        _down_for(registry, 1)
        assert await registry.manifest_store.list() == []  # another caller's lenient read during the outage
        with pytest.raises(EmbedderMismatchError):
            await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=LARGE))

    async def test_an_index_the_manifest_never_named_is_still_searched_with_the_default_model(self) -> None:
        registry = await _registry_holding(M3, points=500)
        await registry.manifest_store.forget("records")
        assert await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=LARGE)) == ["records"]
        with pytest.raises(EmbedderMismatchError):
            await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=M3))


class TestCheckedEveryTime:
    async def test_a_failed_manifest_read_refuses_the_write_instead_of_relabelling(self) -> None:
        registry = await _registry_holding(LARGE, points=500)
        get_config = registry.manifest_store.config_service.get_config.side_effect
        calls = 0

        async def flaky(key, default=None, raise_on_error=False, use_cache=False):  # noqa: ANN202
            nonlocal calls
            calls += 1
            if calls == 1:  # the store is down for this one read only
                if raise_on_error:
                    raise RuntimeError("KV store unreachable")
                return default
            return await get_config(key, default, raise_on_error, use_cache)

        registry.manifest_store.config_service.get_config.side_effect = flaky
        with pytest.raises(RuntimeError):
            await registry._record_in_manifest("records", RecordContext(org_id="o", embedding_model=M3), 1024)
        assert (await registry.manifest_store.get("records", fresh=True)).embedding_model == LARGE

    @pytest.mark.parametrize("expired", [False, True], ids=["fresh cache entry", "expired cache entry"])
    async def test_a_cached_collection_of_another_model_of_the_same_width_is_checked_again(self, expired) -> None:
        registry = await _registry_holding(LARGE, points=500)
        assert await registry.ensure_collection(RecordContext(org_id="o", embedding_model=LARGE), 1024) == "records"
        if expired:
            entries = registry._existence._entries
            for name, entry in list(entries.items()):
                entries[name] = replace(entry, checked_at=entry.checked_at - 10_000)
        with pytest.raises(EmbedderMismatchError):
            await registry.ensure_collection(RecordContext(org_id="o", embedding_model=M3), 1024)
        await registry.drain_refreshes()
        assert (await registry.manifest_store.get("records", fresh=True)).embedding_model == LARGE

    async def test_a_rebuild_for_a_new_model_records_that_model(self) -> None:
        registry = await _registry_holding(LARGE, points=500)
        assert await registry.recreate_records_collections(1024, embedding_model=M3) == ["records"]

        assert (await registry.manifest_store.get("records", fresh=True)).embedding_model == M3
        assert await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=M3)) == ["records"]
        # Served from the cache the rebuild marked, under the model it was rebuilt for.
        assert await registry.ensure_collection(RecordContext(org_id="o", embedding_model=M3), 1024) == "records"
        with pytest.raises(EmbedderMismatchError):
            await registry.resolve_for_query(QueryContext(org_id="o", embedding_model=LARGE))



async def test_the_search_checks_the_model_that_embedded_its_query_not_the_one_cached_since() -> None:
    from unittest.mock import MagicMock

    from app.modules.retrieval.retrieval_service import RetrievalService, _QueryPlan

    service = RetrievalService.__new__(RetrievalService)
    embedder, replacement = MagicMock(model_name=LARGE), MagicMock(model_name=M3)

    async def embed(_text: str) -> list[float]:
        service._cached_dense_embeddings = replacement  # a settings refresh lands while the query is embedded
        return [0.1]

    embedder.aembed_query = AsyncMock(side_effect=embed)
    service._cached_dense_embeddings = embedder
    service.get_embedding_model_instance = AsyncMock(return_value=embedder)
    service._cached_embedding_is_local = False
    service._query_embeddings = None
    service._ensure_sparse_embedder = AsyncMock(return_value=None)
    service._capabilities = MagicMock(supports_sparse_vectors=False, supports_server_side_text_search=False)
    service._accessible_connector_names = AsyncMock(return_value=None)
    asked: list[str | None] = []

    async def resolve(ctx: QueryContext) -> list[str]:
        asked.append(ctx.embedding_model)
        raise EmbedderMismatchError("records")  # stops the search here: only the model asked about matters

    service.collection_registry = MagicMock(resolve_for_query=AsyncMock(side_effect=resolve))
    plan = _QueryPlan()
    for _ in range(2):  # the first attempt, then a re-query that reuses the plan's vectors
        with pytest.raises(EmbedderMismatchError):
            await service._execute_parallel_searches(["q"], None, 5, "o", "u", plan=plan)
    assert asked == [LARGE, LARGE]


class _Embedder:
    """Names its model in one attribute only, as Bedrock's embeddings do in ``model_id``; ``None``: in none."""

    def __init__(self, attr: str | None, model: str) -> None:
        if attr:
            setattr(self, attr, model)

    async def aembed_query(self, _text: str) -> list[float]:
        return [0.1]


@pytest.mark.parametrize(("attr", "refused"), [("model_id", False), ("model_id", True), (None, True)],
                         ids=["model_id of the collection's model", "model_id of another model", "names no model"])
async def test_a_search_names_its_embedder_by_any_attribute_and_an_unnamed_one_is_refused(attr, refused) -> None:
    from unittest.mock import MagicMock

    from app.modules.retrieval.retrieval_service import RetrievalService

    registry = await _registry_holding(LARGE, points=500)
    embedder = _Embedder(attr, M3 if refused else LARGE)
    service = RetrievalService.__new__(RetrievalService)
    service._cached_dense_embeddings = embedder
    service.get_embedding_model_instance = AsyncMock(return_value=embedder)
    service._cached_embedding_is_local = False
    service._query_embeddings = None
    service._ensure_sparse_embedder = AsyncMock(return_value=None)
    service._capabilities = MagicMock(supports_sparse_vectors=False, supports_server_side_text_search=False)
    service._accessible_connector_names = AsyncMock(return_value=None)
    service.collection_registry = registry
    if refused:
        with pytest.raises(EmbedderMismatchError):
            await service._execute_parallel_searches(["q"], None, 5, "o", "u")
    else:
        assert await service._resolve_search_collections("o", "u") == ["records"]
