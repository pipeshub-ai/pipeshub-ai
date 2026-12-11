"""``codeVectorScope`` through ``search_with_filters``: the permission filter, the search and the access check, over a fake store that evaluates
the real ``FilterExpression`` the service builds.

The flag only narrows the vector filter. These tests pin that the default builds the filter it always built, that ``summary`` leaves a code
file's summary point and every other record's points, and that nothing the user may not read is ever returned with either setting.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.modules.retrieval.source_diversity import (
    PER_SOURCE_ENV_VAR,
    POOL_ENV_VAR,
    SOURCE_DIVERSITY_ENV_VAR,
    WINDOW_ENV_VAR,
)
from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
from app.services.vector_db.const.const import CONNECTOR_IDS_FIELD
from app.services.vector_db.filters import build_filter_expression
from app.services.vector_db.models import (
    FieldCondition,
    FilterExpression,
    FilterMode,
    HybridSearchRequest,
    SearchResult,
)
from app.services.vector_db.qdrant.utils import QdrantUtils
from tests.unit.modules.retrieval.test_narrow_access_fallback import (
    APPS,
    ORG,
    _Access,
    _graph,
    _service,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

READABLE_CODE, OTHER_CODE = "code-a", "code-b"
TEXT, TABLE = "text-a", "table-a"


def _point(vrid: str, kind: str, n: int, score: float, *, block_type: str | None, app: str = APPS[0]) -> SearchResult:
    metadata: dict[str, Any] = {"virtualRecordId": vrid, "orgId": ORG, "blockId": f"{vrid}-{kind}-{n}"}
    if block_type:
        metadata["blockType"] = block_type
    return SearchResult(id=f"{vrid}#{kind}{n}", score=score,
                        payload={"page_content": f"{vrid} {kind} {n}", "metadata": metadata, CONNECTOR_IDS_FIELD: [app]})


def _corpus() -> list[SearchResult]:
    points: list[SearchResult] = []
    for vrid in (READABLE_CODE, OTHER_CODE):          # a code file: four function units, a class, a residue, a summary (as the indexer writes them)
        points += [_point(vrid, "unit", i, 0.99 - len(points) / 1000, block_type=None) for i in range(4)]
        points += [_point(vrid, "class", 0, 0.98 - len(points) / 1000, block_type=None),
                   _point(vrid, "residue", 0, 0.97 - len(points) / 1000, block_type=None),
                   _point(vrid, "summary", 0, 0.5 - len(points) / 1000, block_type="record_summary")]
    points += [_point(TEXT, "text", i, 0.6 - i / 1000, block_type="text") for i in range(3)]
    points += [_point(TABLE, "row", 0, 0.55, block_type="table_row"), _point(TABLE, "image", 0, 0.54, block_type="image")]
    points.sort(key=lambda p: -p.score)
    return points


def _values(cond: FieldCondition) -> list:
    return list(cond.values) if cond.values is not None else [cond.value]


@dataclass
class _Store:
    """A vector store over real filter expressions: MUST ANDs, SHOULD is any-of, a missing field matches nothing."""

    points: list[SearchResult] = field(default_factory=_corpus)
    requests: list[HybridSearchRequest] = field(default_factory=list)

    async def filter_collection(self, must: dict | None = None, should: dict | None = None) -> FilterExpression:
        return build_filter_expression(FilterMode.MUST, must=must, should=should, build_conditions=QdrantUtils.build_conditions_generic)

    @staticmethod
    def _field(point: SearchResult, key: str) -> Any:  # noqa: ANN401
        node: Any = point.payload
        for part in key.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        return node

    def _hit(self, point: SearchResult, cond: FieldCondition) -> bool:
        have = self._field(point, cond.key)
        have = have if isinstance(have, list) else [have]
        return any(h in _values(cond) for h in have if h is not None)

    def _matches(self, point: SearchResult, flt: FilterExpression) -> bool:
        if not all(self._hit(point, c) for c in flt.must):
            return False
        return not flt.should or any(self._hit(point, c) for c in flt.should)

    async def query_nearest_points(self, collection_name: str, requests: list[HybridSearchRequest]) -> list[list[SearchResult]]:
        self.requests.extend(requests)
        return [[p for p in self.points if self._matches(p, r.filter)][: r.limit] for r in requests]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("SEARCH_NARROW_ACCESS_FALLBACK", "FUSION_RECORD_CUT", "HIGH_ACCURACY_MODE"):
        monkeypatch.delenv(name, raising=False)
    mod._user_cache.clear()
    mod.narrow_access_memo.clear()
    with patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})):
        yield
    mod._user_cache.clear()
    mod.narrow_access_memo.clear()


ALL = {READABLE_CODE, OTHER_CODE, TEXT, TABLE}
ACCESS = _Access(readable={READABLE_CODE, TEXT, TABLE}, enumerated={READABLE_CODE, TEXT, TABLE})


async def _run(scope: str | None, *, containers: bool, **kwargs: Any) -> tuple[list[str], _Store]:  # noqa: ANN401
    store = _Store()
    service = _service(store, _graph(ACCESS), containers=containers)
    extra = {} if scope is None and not kwargs.pop("pass_none", False) else {"code_vector_scope": scope}
    response = await service.search_with_filters(["q"], "alice", ORG, limit=40, **extra, **kwargs)
    return [hit["metadata"]["point_id"] for hit in response.get("searchResults", [])], store


GOLDEN_DEFAULT = sorted(
    p.id for p in _corpus() if p.payload["metadata"]["virtualRecordId"] in ACCESS.readable
)
GOLDEN_SUMMARY = sorted(
    p.id for p in _corpus()
    if p.payload["metadata"]["virtualRecordId"] in ACCESS.readable
    and (p.payload["metadata"]["virtualRecordId"] != READABLE_CODE or p.payload["metadata"].get("blockType") == "record_summary")
)


@pytest.mark.asyncio
@pytest.mark.parametrize("containers", [True, False], ids=["container path", "record-id path"])
class TestCodeVectorScope:
    async def test_the_default_returns_every_readable_point(self, containers: bool) -> None:
        ids, _ = await _run(None, containers=containers)
        assert sorted(ids) == GOLDEN_DEFAULT and len(GOLDEN_DEFAULT) == 12

    async def test_units_and_no_flag_build_the_same_filter_and_return_the_same_ids(self, containers: bool) -> None:
        none_ids, none_store = await _run(None, containers=containers)
        units_ids, units_store = await _run("units", containers=containers)
        assert units_ids == none_ids
        assert [r.filter for r in units_store.requests] == [r.filter for r in none_store.requests] != []
        assert all(not any(c.key == "metadata.blockType" for c in r.filter.must) for r in none_store.requests)

    async def test_summary_returns_the_code_summary_and_every_non_code_point_and_no_code_unit(self, containers: bool) -> None:
        ids, _ = await _run("summary", containers=containers)
        assert sorted(ids) == GOLDEN_SUMMARY
        code_ids = [i for i in ids if i.startswith(f"{READABLE_CODE}#")]
        assert code_ids == [f"{READABLE_CODE}#summary0"]
        assert len(ids) == len(GOLDEN_DEFAULT) - 6          # four units, the class and the residue

    async def test_nothing_unreadable_is_returned_with_or_without_the_flag(self, containers: bool) -> None:
        default, _ = await _run("units", containers=containers)
        summary, store = await _run("summary", containers=containers)
        assert set(summary) <= set(default)
        for ids in (default, summary):
            assert not any(i.startswith(f"{OTHER_CODE}#") for i in ids)
        # every request the flag made still pins the org
        assert all(any(c.key == "metadata.orgId" for c in r.filter.must) for r in store.requests)

    async def test_a_tool_scoped_search_narrows_the_same_way(self, containers: bool) -> None:
        ids, store = await _run("summary", containers=containers, virtual_record_ids_from_tool=[READABLE_CODE, TEXT, OTHER_CODE])
        assert sorted(ids) == sorted(i for i in GOLDEN_SUMMARY if i.split("#")[0] in (READABLE_CODE, TEXT))
        assert all(any(c.key == "metadata.blockType" for c in r.filter.must) for r in store.requests)


@pytest.mark.asyncio
async def test_the_record_id_fallback_and_the_deeper_read_keep_the_flag() -> None:
    """A container search the access check cuts short moves to the record-id filter: that filter is narrowed too."""
    store = _Store()
    graph = _graph(ACCESS)
    service = _service(store, graph)
    graph.get_accessible_containers = AsyncMock(return_value=AccessibleContainers(app_ids=frozenset(APPS)))
    narrowed: list[bool] = []
    original = service._permission_filter

    async def spy(*args: Any, **kwargs: Any):  # noqa: ANN401, ANN202
        narrowed.append(kwargs.get("code_vector_scope") == "summary")
        return await original(*args, **kwargs)

    service._permission_filter = spy
    await service.search_with_filters(["q"], "alice", ORG, limit=40, code_vector_scope="summary")
    assert narrowed and all(narrowed)
    assert await service._search_by_record_ids(
        ["q"], 10, ORG, "alice", "alice", {}, None, None, None, [], mod._QueryPlan(), "summary") is not None
    assert narrowed[-1] is True


@pytest.mark.asyncio
async def test_the_keyword_search_ignores_the_flag() -> None:
    import inspect
    assert "code_vector_scope" not in inspect.signature(mod.RetrievalService.search_lexical).parameters


def _narrowed(request: HybridSearchRequest) -> bool:
    return any(c.key == "metadata.blockType" for c in request.filter.must)


def _by_record_ids(request: HybridSearchRequest) -> bool:
    return any(c.key == "metadata.virtualRecordId" for c in request.filter.must)


@pytest.mark.asyncio
async def test_the_record_id_fallback_search_is_narrowed_by_the_flag() -> None:
    """The container search is cut short by the access check, so the page is searched again by record ids (``_search_by_record_ids``).
    Whatever request that second search makes carries the narrowing: a caller of it that drops the flag leaves a code file's units in."""
    store = _Store()
    service = _service(store, _graph(ACCESS))
    with patch.object(mod.RetrievalService, "_narrow_shortfall", staticmethod(lambda **_: True)):
        response = await service.search_with_filters(["q"], "alice", ORG, limit=40, code_vector_scope="summary")
    by_ids = [r for r in store.requests if _by_record_ids(r)]
    assert by_ids, "the fallback search by record ids did not run"
    assert all(_narrowed(r) for r in store.requests)
    ids = sorted(hit["metadata"]["point_id"] for hit in response["searchResults"])
    assert ids == GOLDEN_SUMMARY


@pytest.mark.asyncio
async def test_the_record_id_fallback_search_is_the_default_one_without_the_flag() -> None:
    store = _Store()
    service = _service(store, _graph(ACCESS))
    with patch.object(mod.RetrievalService, "_narrow_shortfall", staticmethod(lambda **_: True)):
        await service.search_with_filters(["q"], "alice", ORG, limit=40)
    assert any(_by_record_ids(r) for r in store.requests)
    assert not any(_narrowed(r) for r in store.requests)


@pytest.mark.asyncio
async def test_the_deeper_read_of_the_source_diversity_search_is_narrowed_by_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """``SEARCH_SOURCE_DIVERSITY`` reads deeper for candidates, and that read goes by record ids when the page did (here the narrow-access
    fallback moved it): it is narrowed too. Two record-id searches run (the page's and the deeper one's), each at its own depth."""
    for name, value in ((SOURCE_DIVERSITY_ENV_VAR, "true"), (WINDOW_ENV_VAR, "6"), (PER_SOURCE_ENV_VAR, "3"), (POOL_ENV_VAR, "20")):
        monkeypatch.setenv(name, value)
    store = _Store()
    service = _service(store, _graph(ACCESS))
    with patch.object(mod, "describe_search_records", AsyncMock()), \
            patch.object(mod.RetrievalService, "_narrow_shortfall", staticmethod(lambda **_: True)):
        response = await service.search_with_filters(["q"], "alice", ORG, limit=6, knowledge_search=True, code_vector_scope="summary")
    by_ids = [r for r in store.requests if _by_record_ids(r)]
    assert sorted({r.limit for r in by_ids}) == [6, 20], [r.limit for r in store.requests]      # the page's search and the deeper read
    assert all(_narrowed(r) for r in store.requests)
    assert not any(i["metadata"]["point_id"].startswith(f"{READABLE_CODE}#unit") for i in response["searchResults"])


def _held_to(request: HybridSearchRequest, vrids: list[str]) -> bool:
    held = [set(c.values or ()) for c in request.filter.must if c.key == "metadata.virtualRecordId"]
    return bool(held) and all(ids and ids <= set(vrids) for ids in held)


@pytest.mark.asyncio
async def test_the_record_id_fallback_search_keeps_the_searchs_own_narrowing() -> None:
    """A narrowing (``extra_vector_narrowing``) holds the search to its records. When the container search is cut short and the page is
    searched again by record ids, that search is held to it too: no request runs without it, and no other readable record is returned."""
    from app.modules.retrieval.selection_scope import VectorNarrowing

    store = _Store()
    service = _service(store, _graph(ACCESS))
    narrowing = VectorNarrowing(key="virtualRecordId", values=[TEXT])
    with patch.object(mod.RetrievalService, "_narrow_shortfall", staticmethod(lambda **_: True)), \
            patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=narrowing)):
        response = await service.search_with_filters(["q"], "alice", ORG, limit=40, filter_groups={"projectApps": list(APPS)})
    by_ids = [r for r in store.requests if _by_record_ids(r)]
    assert by_ids, "the fallback search by record ids did not run"
    assert all(_held_to(r, [TEXT]) for r in by_ids)
    returned = {hit["metadata"]["virtualRecordId"] for hit in response["searchResults"]}
    assert returned == {TEXT}


@pytest.mark.asyncio
async def test_the_deeper_read_by_record_ids_keeps_the_searchs_own_narrowing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The source diversity search's deeper read goes by record ids after the fallback: it is held to the narrowing as the page is."""
    from app.modules.retrieval.selection_scope import VectorNarrowing

    for name, value in ((SOURCE_DIVERSITY_ENV_VAR, "true"), (WINDOW_ENV_VAR, "6"), (PER_SOURCE_ENV_VAR, "3"), (POOL_ENV_VAR, "20")):
        monkeypatch.setenv(name, value)
    store = _Store()
    service = _service(store, _graph(ACCESS))
    narrowing = VectorNarrowing(key="virtualRecordId", values=[TEXT, TABLE])
    with patch.object(mod, "describe_search_records", AsyncMock()), \
            patch.object(mod.RetrievalService, "_narrow_shortfall", staticmethod(lambda **_: True)), \
            patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=narrowing)):
        response = await service.search_with_filters(
            ["q"], "alice", ORG, limit=6, knowledge_search=True, filter_groups={"projectApps": list(APPS)},
        )
    by_ids = [r for r in store.requests if _by_record_ids(r)]
    assert 20 in {r.limit for r in by_ids}, [r.limit for r in store.requests]     # the deeper read ran by record ids
    assert all(_held_to(r, [TEXT, TABLE]) for r in by_ids)
    assert {hit["metadata"]["virtualRecordId"] for hit in response["searchResults"]} <= {TEXT, TABLE}
