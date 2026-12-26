"""A search given a dense wait (``dense_wait_seconds``): when the question's dense vector does not come in time, the same search runs
its sparse leg alone (same filter, the sparse vector computed in this process) and says so; a store that keeps no sparse vectors, or a
question with no word the sparse index keeps, answers ``denseLate`` instead of a ranking. Time here is a fake clock: nothing waits on
the wall clock."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from qdrant_client import models

from app.exceptions.fastapi_responses import Status
from app.modules.retrieval import retrieval_service as rs
from app.modules.retrieval.narrowing_chunks import merge_chunk_responses
from app.modules.retrieval.record_query.text_step import (
    TEXT_DEADLINE_SECONDS,
    TEXT_EMBED_WAIT_SECONDS,
)
from app.modules.retrieval.retrieval_service import DenseEmbedLate, _QueryPlan
from app.services.vector_db.models import SparseVector
from app.services.vector_db.opensearch.opensearch import _OS_CAPABILITIES
from app.services.vector_db.pgvector.pgvector import _CAPABILITIES as _PG_CAPABILITIES
from app.services.vector_db.qdrant.qdrant import _QDRANT_CAPABILITIES
from app.services.vector_db.redis.redis_vector import _REDIS_CAPABILITIES

SPARSE = SparseVector(indices=[3, 9], values=[1.0, 0.5])
DENSE = [0.1, 0.2, 0.3]


class FakeClock:
    """Time moves only when the test advances it."""

    def __init__(self) -> None:
        self.now = 0.0
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    async def sleep(self, seconds: float) -> None:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._sleepers.append((self.now + seconds, fut))
        await fut

    async def settle(self) -> None:
        for _ in range(50):
            await asyncio.sleep(0)

    async def advance(self, seconds: float) -> None:
        self.now += seconds
        for due, fut in self._sleepers:
            if due <= self.now and not fut.done():
                fut.set_result(None)
        self._sleepers = [(d, f) for d, f in self._sleepers if not f.done()]
        await self.settle()


@pytest.fixture(autouse=True)
def _a_user_with_a_graph_key(mock_graph_provider) -> None:
    mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "test@example.com"}
    rs._user_cache.clear()
    yield
    rs._user_cache.clear()


@pytest.fixture
def retrieval_service(logger, mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store):  # noqa: ANN201
    registry = MagicMock()
    registry.strategy_name = "single"
    registry.resolve_for_query = AsyncMock(return_value=["test_collection"])
    with patch.object(rs, "SparseEmbedder"):
        yield rs.RetrievalService(
            logger=logger, config_service=mock_config_service, collection_registry=registry,
            vector_db_service=mock_vector_db_service, graph_provider=mock_graph_provider, blob_store=mock_blob_store,
        )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(rs, "_sleep", fake.sleep)
    return fake


def _embedder(clock: FakeClock, takes: float) -> AsyncMock:
    async def embed(_text: str) -> list[float]:
        await clock.sleep(takes)
        return DENSE

    dense = AsyncMock()
    dense.aembed_query = AsyncMock(side_effect=embed)
    return dense


def _service(retrieval_service, mock_vector_db_service, clock: FakeClock, *, takes: float, capabilities, sparse=SPARSE):  # noqa: ANN202
    retrieval_service.get_embedding_model_instance = AsyncMock(return_value=_embedder(clock, takes))
    retrieval_service._capabilities = capabilities
    sparse_embedder = MagicMock()
    sparse_embedder.embed_query = AsyncMock(return_value=sparse)
    retrieval_service._ensure_sparse_embedder = AsyncMock(return_value=sparse_embedder)
    mock_vector_db_service.query_nearest_points.return_value = [[]]
    return retrieval_service


async def _search(service, clock: FakeClock, plan: _QueryPlan, *, advance: float):  # noqa: ANN202
    task = asyncio.ensure_future(service._execute_parallel_searches(["checkout latency"], models.Filter(must=[]), 10, "org-1", plan=plan))
    await clock.settle()
    await clock.advance(advance)
    return await asyncio.wait_for(task, timeout=5)


def _sent(mock_vector_db_service) -> list:
    return mock_vector_db_service.query_nearest_points.call_args.kwargs["requests"]


def test_the_wait_leaves_part_of_the_text_deadline_for_the_access_check_and_the_search() -> None:
    assert 0 < TEXT_EMBED_WAIT_SECONDS < TEXT_DEADLINE_SECONDS


async def test_an_embed_slower_than_the_wait_runs_the_same_search_on_its_sparse_leg_alone(
    retrieval_service, mock_vector_db_service, clock: FakeClock,
) -> None:
    service = _service(retrieval_service, mock_vector_db_service, clock, takes=30.0, capabilities=_QDRANT_CAPABILITIES)
    plan = _QueryPlan(dense_wait=TEXT_EMBED_WAIT_SECONDS)
    await _search(service, clock, plan, advance=TEXT_EMBED_WAIT_SECONDS)
    (request,) = _sent(mock_vector_db_service)
    assert (request.dense_query, request.sparse_query) == (None, SPARSE)
    assert request.filter == models.Filter(must=[])                    # the same filter the full search would have sent
    assert plan.sparse_only and plan.dense == [None]
    # A retry of the same search reuses what it has: still words only, no second dense embed.
    calls = service.get_embedding_model_instance.await_count
    await service._execute_parallel_searches(["checkout latency"], models.Filter(must=[]), 20, "org-1", plan=plan)
    assert _sent(mock_vector_db_service)[0].dense_query is None and service.get_embedding_model_instance.await_count == calls


async def test_an_embed_inside_the_wait_runs_the_full_hybrid_search(
    retrieval_service, mock_vector_db_service, clock: FakeClock,
) -> None:
    service = _service(retrieval_service, mock_vector_db_service, clock, takes=0.5, capabilities=_QDRANT_CAPABILITIES)
    plan = _QueryPlan(dense_wait=TEXT_EMBED_WAIT_SECONDS)
    await _search(service, clock, plan, advance=0.5)
    (request,) = _sent(mock_vector_db_service)
    assert (request.dense_query, request.sparse_query) == (DENSE, SPARSE) and not plan.sparse_only


async def test_without_a_wait_the_search_waits_for_the_dense_vector_as_before(
    retrieval_service, mock_vector_db_service, clock: FakeClock,
) -> None:
    service = _service(retrieval_service, mock_vector_db_service, clock, takes=30.0, capabilities=_QDRANT_CAPABILITIES)
    plan = _QueryPlan()
    task = asyncio.ensure_future(service._execute_parallel_searches(["q"], models.Filter(must=[]), 10, "org-1", plan=plan))
    await clock.advance(TEXT_EMBED_WAIT_SECONDS)
    assert not task.done()
    await clock.advance(30.0)
    await asyncio.wait_for(task, timeout=5)
    assert _sent(mock_vector_db_service)[0].dense_query == DENSE and not plan.sparse_only


@pytest.mark.parametrize(("capabilities", "words_only"), [
    pytest.param(_QDRANT_CAPABILITIES, True, id="qdrant"),
    pytest.param(_PG_CAPABILITIES, True, id="pgvector"),
    pytest.param(_OS_CAPABILITIES, False, id="opensearch"),
    pytest.param(_REDIS_CAPABILITIES, False, id="redis"),
])
async def test_every_store_ranks_by_its_sparse_leg_or_says_the_dense_vector_was_late(
    retrieval_service, mock_vector_db_service, clock: FakeClock, capabilities, words_only: bool,
) -> None:
    """Qdrant and pgvector keep sparse vectors and rank by them alone; OpenSearch and Redis keep none (their word leg is the store's
    own text search over the dense request), so the ranking is left undone rather than run on something else."""
    service = _service(retrieval_service, mock_vector_db_service, clock, takes=30.0, capabilities=capabilities)
    plan = _QueryPlan(dense_wait=TEXT_EMBED_WAIT_SECONDS)
    if words_only:
        await _search(service, clock, plan, advance=TEXT_EMBED_WAIT_SECONDS)
        assert _sent(mock_vector_db_service)[0].dense_query is None and plan.sparse_only
        return
    with pytest.raises(DenseEmbedLate):
        await _search(service, clock, plan, advance=TEXT_EMBED_WAIT_SECONDS)
    mock_vector_db_service.query_nearest_points.assert_not_awaited()
    assert not plan.sparse_only


async def test_a_question_with_no_word_the_sparse_index_keeps_is_late_not_a_filter_only_search(
    retrieval_service, mock_vector_db_service, clock: FakeClock,
) -> None:
    service = _service(retrieval_service, mock_vector_db_service, clock, takes=30.0, capabilities=_QDRANT_CAPABILITIES,
                       sparse=SparseVector(indices=[], values=[]))
    with pytest.raises(DenseEmbedLate):
        await _search(service, clock, _QueryPlan(dense_wait=TEXT_EMBED_WAIT_SECONDS), advance=TEXT_EMBED_WAIT_SECONDS)
    mock_vector_db_service.query_nearest_points.assert_not_awaited()


async def test_a_dense_embed_that_fails_inside_the_wait_fails_the_search_as_before(
    retrieval_service, mock_vector_db_service, clock: FakeClock,
) -> None:
    service = _service(retrieval_service, mock_vector_db_service, clock, takes=0.0, capabilities=_QDRANT_CAPABILITIES)
    dense = AsyncMock()
    dense.aembed_query = AsyncMock(side_effect=ValueError("bad input"))
    service.get_embedding_model_instance = AsyncMock(return_value=dense)
    with pytest.raises(ValueError, match="bad input"):
        await _search(service, clock, _QueryPlan(dense_wait=TEXT_EMBED_WAIT_SECONDS), advance=0.0)


# ---- what the search answers ----

def _readable(mock_graph_provider) -> None:
    mock_graph_provider.get_accessible_virtual_record_ids.return_value = {"vr1": "rec1"}
    mock_graph_provider.get_records_by_record_ids.return_value = [
        {"_key": "rec1", "virtualRecordId": "vr1", "origin": "UPLOAD", "recordName": "Doc 1",
         "webUrl": "https://example.com/doc", "mimeType": "application/pdf"},
    ]
    from tests.unit.modules.retrieval.test_retrieval_service import _admits

    mock_graph_provider.check_access = _admits({"vr1": "rec1"})


async def test_a_words_only_search_says_so_and_the_wait_reaches_the_embed(retrieval_service, mock_graph_provider) -> None:
    _readable(mock_graph_provider)
    seen: list[float | None] = []

    async def words_only(queries, flt, limit, org_id, user_id=None, *, plan=None, record_cut=None):  # noqa: ANN202
        seen.append(plan.dense_wait)
        plan.sparse_only = True
        return [{"score": 0.9, "content": "body", "citationType": "vectordb|document",
                 "metadata": {"virtualRecordId": "vr1", "recordId": "rec1", "orgId": "o1", "origin": "UPLOAD",
                              "recordName": "Doc 1", "mimeType": "application/pdf"}}]

    retrieval_service._execute_parallel_searches = AsyncMock(side_effect=words_only)
    result = await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", dense_wait_seconds=1.5)
    assert seen and set(seen) == {1.5}
    assert result["status"] == Status.SUCCESS.value and result["sparseOnly"] is True


async def test_a_search_with_no_sparse_leg_to_fall_back_on_answers_dense_late(retrieval_service, mock_graph_provider) -> None:
    _readable(mock_graph_provider)
    retrieval_service._execute_parallel_searches = AsyncMock(side_effect=DenseEmbedLate())
    result = await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", dense_wait_seconds=1.5)
    assert result["status"] == Status.SEARCH_TIMED_OUT.value and result["denseLate"] is True
    assert result["searchResults"] == []


async def test_a_full_search_carries_no_words_only_flag(retrieval_service, mock_graph_provider) -> None:
    _readable(mock_graph_provider)
    retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])
    result = await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1")
    assert "sparseOnly" not in result and "denseLate" not in result


def test_a_merge_of_parts_keeps_the_words_only_flag_of_any_part() -> None:
    hit = {"score": 0.9, "content": "x", "metadata": {"virtualRecordId": "v1", "recordId": "r1"}}
    parts = [
        {"status": Status.SUCCESS.value, "searchResults": [hit], "records": [], "virtual_to_record_map": {}},
        {"status": Status.SUCCESS.value, "searchResults": [], "records": [], "virtual_to_record_map": {}, "sparseOnly": True},
    ]
    assert merge_chunk_responses(parts, 10).get("sparseOnly") is True
