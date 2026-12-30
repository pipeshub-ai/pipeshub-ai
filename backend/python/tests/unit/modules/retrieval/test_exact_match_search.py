"""The exact-match pin through `search_with_filters` (record-id and container paths, record cut off and on) and
through `_run_searches` with several collections and several queries."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.modules.retrieval.record_cut import FUSION_RECORD_CUT_ENV_VAR
from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
from app.services.vector_db.models import ScoreSemantics, SearchResult
from tests.unit.modules.retrieval.test_record_cut_search import (
    ORG_1,
    _FakeStore,
    _graph,
    _points,
    _service,
    _shown,
)
from tests.unit.modules.retrieval.test_search_fanout import _service as _fanout_service

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.asyncio

LOOKUP = "where is isIdValue defined"


@pytest.fixture(autouse=True)
def _isolated() -> Iterator[None]:
    mod._user_cache.clear()
    with patch(
        "app.agents.actions.knowledge_graph.location.resolve_ancestor_locations",
        AsyncMock(return_value={}),
    ):
        yield
    mod._user_cache.clear()


def _store(holder: str | None) -> _FakeStore:
    """The record-cut corpus, with point `holder` (``record#block``) holding the identifier."""
    points = _points()
    for point in points:
        if point.id == holder:
            point.payload["page_content"] = "def isIdValue(value): ..."
    return _FakeStore(points=points)


def _container_path(service: mod.RetrievalService, graph: AsyncMock) -> None:
    graph.get_accessible_containers = AsyncMock(return_value=AccessibleContainers(app_ids=frozenset({"app-1"})))


async def _search(holder: str | None, query: str, *, container: bool = False, user: str = "alice") -> dict:
    graph = _graph()
    service = _service(_store(holder), graph)
    if container:
        _container_path(service, graph)
    with patch.object(mod, "SEARCH_CONTAINER_FILTER", container):
        response = await service.search_with_filters([query], user, ORG_1, limit=20)
    assert bool(graph.get_accessible_containers.await_count) is container  # the arm takes the route it names
    return response


def _ranked(response: dict) -> list[tuple[str, float]]:
    return [(hit["metadata"]["point_id"], hit["score"]) for hit in response["searchResults"]]


@pytest.fixture(params=[None, "true"], ids=["cut-off", "cut-on"])
def record_cut(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HIGH_ACCURACY_MODE", raising=False)
    if request.param is None:
        monkeypatch.delenv(FUSION_RECORD_CUT_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(FUSION_RECORD_CUT_ENV_VAR, request.param)


@pytest.mark.usefixtures("record_cut")
class TestThroughSearch:
    @pytest.mark.parametrize("container", [False, True], ids=["record-id", "container"])
    async def test_the_hit_holding_the_identifier_comes_first(self, container: bool) -> None:
        response = await _search("r0#0", LOOKUP, container=container)

        shown = _shown(response)
        assert shown[0] == "r0#0"
        assert response["searchResults"][0]["score"] > max(hit["score"] for hit in response["searchResults"][1:])

    @pytest.mark.parametrize("container", [False, True], ids=["record-id", "container"])
    async def test_a_question_is_ranked_exactly_as_before(self, container: bool) -> None:
        question = "how are id values checked"

        with_holder = await _search("r0#0", question, container=container)
        without = await _search(None, question, container=container)

        assert _ranked(with_holder) == _ranked(without)

    async def test_a_holder_the_reader_may_not_see_changes_nothing(self) -> None:
        """Container path: `secret#3` holds the token and is pinned to the top of the store's answer (bob, who may
        read it, sees it first), then the verifier drops it for alice, whose order is what she gets with no holder."""
        pinned_for_bob = await _search("secret#3", LOOKUP, container=True, user="bob")
        denied = await _search("secret#3", LOOKUP, container=True)
        plain = await _search(None, LOOKUP, container=True)

        assert _shown(pinned_for_bob)[0] == "secret#3"
        assert "secret" not in {hit["metadata"]["virtualRecordId"] for hit in denied["searchResults"]}
        assert _shown(denied) == _shown(plain)


def _hit(pid: str, score: float, text: str | None = None, vrid: str | None = None) -> SearchResult:
    return SearchResult(id=pid, score=score, payload={
        "page_content": text or pid, "metadata": {"virtualRecordId": vrid or pid, "blockId": pid},
    })


async def _run(svc: mod.RetrievalService, queries: list[str]) -> list[dict]:
    return await svc._run_searches(queries, {}, 10, "org-1", "u-1", [[0.1]] * len(queries), [None] * len(queries))


class TestRunSearches:
    async def test_across_collections_the_pin_tops_every_collections_score(self) -> None:
        svc = _fanout_service(collections=("a_records", "b_records"), semantics=ScoreSemantics.RANK_FUSED)

        async def query(collection_name: str, requests: list) -> list[list[SearchResult]]:
            if collection_name == "a_records":
                return [[_hit("a1", 0.01), _hit("a2", 0.009, "isIdValue here")]]
            return [[_hit("b1", 0.99), _hit("b2", 0.98)]]

        svc.vector_db_service.query_nearest_points = AsyncMock(side_effect=query)

        results = await _run(svc, [LOOKUP])

        assert results[0]["metadata"]["point_id"] == "a2"
        assert results[0]["score"] > max(r["score"] for r in results[1:])

    async def test_with_query_variants_the_pinned_copy_survives_the_dedupe_and_the_score_sort(self) -> None:
        svc = _fanout_service()
        svc.vector_db_service.query_nearest_points = AsyncMock(return_value=[
            [_hit("t1", 0.8), _hit("h", 0.5, "isIdValue here")],
            [_hit("r1", 1.0), _hit("h", 0.9, "isIdValue here")],
        ])

        results = await _run(svc, [LOOKUP, "the value id validator"])

        by_score = sorted(results, key=lambda r: r["score"], reverse=True)
        assert by_score[0]["metadata"]["point_id"] == "h"
        assert [r["metadata"]["point_id"] for r in results].count("h") == 1
        assert by_score[0]["score"] > 1.0

    async def test_a_holder_past_the_pin_depth_stays_where_it_was(self) -> None:
        svc = _fanout_service()
        batch = [_hit(f"p{i}", 1.0 - i / 100) for i in range(30)]
        batch[25] = _hit("p25", 0.75, "isIdValue here")
        svc.vector_db_service.query_nearest_points = AsyncMock(return_value=[batch])

        results = await svc._run_searches([LOOKUP], {}, 30, "org-1", "u-1", [[0.1]], [None])

        assert [r["metadata"]["point_id"] for r in results] == [f"p{i}" for i in range(30)]
