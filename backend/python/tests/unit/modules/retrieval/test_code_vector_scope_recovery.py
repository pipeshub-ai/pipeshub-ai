"""A collection not ready for the symbol scope refuses the search from every recovery path, not only the first read.

The record-id retry, the wider re-query and the diversity read each keep an earlier answer when a later read fails. A refusal for the
scope is not such a failure: the earlier answer would leave code units in without saying so.
"""
from __future__ import annotations

import logging
import random
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.services.vector_db.redis.errors import FilterFieldNotIndexed, IndexBackfilling
from tests.unit.modules.retrieval.test_narrow_access_fallback import (
    ORG,
    _Access,
    _corpus,
    _FakeStore,
    _graph,
)
from tests.unit.modules.retrieval.test_narrow_access_fallback import (
    _service as _narrow_service,
)

pytestmark = pytest.mark.asyncio


def _not_ready(kind: str) -> Exception:
    return IndexBackfilling("late_idx", 0.4) if kind == "backfilling" else FilterFieldNotIndexed("late_idx", {"metadata_unitKind"})


def _service(store: _FakeStore, graph: AsyncMock) -> mod.RetrievalService:
    graph.get_knowledge_hub_access_v3 = AsyncMock(return_value={"gated_app_ids": []})
    service = _narrow_service(store, graph, containers=True)
    service.logger = logging.getLogger("test.code_scope.recovery")
    store.transient_search_error = lambda _error: None      # type: ignore[attr-defined]
    return service


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SEARCH_NARROW_ACCESS_FALLBACK", "FUSION_RECORD_CUT", "HIGH_ACCURACY_MODE"):
        monkeypatch.delenv(name, raising=False)
    mod._user_cache.clear()
    mod.narrow_access_memo.clear()


@pytest.mark.usefixtures("container_filter_on")
@pytest.mark.parametrize("kind", ["backfilling", "field missing"])
async def test_a_not_ready_record_id_retry_refuses_the_search_instead_of_keeping_the_admitted_page(kind: str) -> None:
    corpus = _corpus(9, records=400)
    readable = set(random.Random(9).sample(corpus.vrids, 200))       # half readable: the container attempt falls short and the search moves
    store = _FakeStore(list(corpus.points))
    answer = store.query_nearest_points
    routes: list[str] = []

    async def by_filter(collection_name: str, requests: list) -> list:
        if any("virtualRecordId" in r.filter["must"] for r in requests):      # the record-id filter: only the retry uses it
            routes.append("record_ids")
            raise _not_ready(kind)
        routes.append("containers")
        return await answer(collection_name, requests)

    store.query_nearest_points = by_filter      # type: ignore[method-assign]
    service = _service(store, _graph(_Access(readable, set(readable))))

    response = await service.search_with_filters(["q"], "alice", ORG, limit=10)

    # The container page was admitted first; the record-id retry's refusal still wins over it.
    assert routes[0] == "containers" and routes[-1] == "record_ids", routes
    assert response["status"] == "code_vector_scope_not_ready" and response["status_code"] == 422 and response["searchResults"] == []


@pytest.mark.usefixtures("container_filter_on")
@pytest.mark.parametrize("kind", ["backfilling", "field missing"])
async def test_a_not_ready_wider_requery_refuses_the_search_instead_of_keeping_the_first_attempt(kind: str) -> None:
    corpus = _corpus(5, records=40)
    store = _FakeStore(list(corpus.points))
    answer = store.query_nearest_points
    calls = 0

    async def second_read_not_ready(collection_name: str, requests: list) -> list:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise _not_ready(kind)
        return await answer(collection_name, requests)

    store.query_nearest_points = second_read_not_ready      # type: ignore[method-assign]
    service = _service(store, _graph(_Access(set(corpus.vrids), set(corpus.vrids))))

    with patch.object(mod.RetrievalService, "_should_requery", MagicMock(return_value=True)):
        response = await service.search_with_filters(["q"], "alice", ORG, limit=10)

    assert calls > 1, "the second attempt did not run: the test does not reach the handler"
    assert response["status"] == "code_vector_scope_not_ready" and response["status_code"] == 422


@pytest.mark.parametrize("kind", ["backfilling", "field missing"])
async def test_a_not_ready_diversity_read_refuses_the_search_instead_of_keeping_the_plain_result(kind: str) -> None:
    service = _service(_FakeStore([]), _graph(_Access(set(), set())))
    with patch.object(service, "_execute_parallel_searches", AsyncMock(return_value=[])), \
            patch.object(service, "_keep_permitted_hits", AsyncMock(side_effect=_not_ready(kind))), pytest.raises((IndexBackfilling, FilterFieldNotIndexed)):
        await service._diversity_candidates(
            ["q"], {}, 40, "o1", "u1", mod._QueryPlan(), containers=None, enumerated={},
            by_record_ids=AsyncMock(), record_ids_first=False, record_cut=None, allow_requery=False,
            user_key="k1", scope_connector_ids=None, scopes=[],
        )
