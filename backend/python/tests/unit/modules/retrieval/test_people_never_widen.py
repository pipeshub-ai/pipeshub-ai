"""``search_with_filters`` with people, entity filters and tool ids combined never widens the vector filter.

The record-filter engine is the only path under people; here it is replaced by a fake that answers what the engine's
contract says it answers (the readable matches, and on a caller's behalf only copies the caller may read too), so the
service around it is what is tested. Seeded combinations (fixed seeds, so CI is deterministic): the ids the vector query
is confined to are always inside readable ∩ people ∩ tool ids ∩ entity matches, no container is used, and nothing left
reads as "no results", never as an unfiltered search. A delegated search with people admits nothing published, names the
caller as ``self`` and is bounded by the caller's own copies. The engine's own rules are in
``test_record_filter_engine.py``; on real stores in ``tests/integration/graph_db``.
"""

from __future__ import annotations

import random
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.fastapi_responses import Status
from app.modules.retrieval import retrieval_service as rs
from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
from tests.unit.modules.retrieval.test_retrieval_service import (  # noqa: F401 (pytest fixtures)
    _a_user_with_a_graph_key,
    _admits,
    _clear_user_cache,
    _patch_sparse,
    retrieval_service,
)

ACCESSIBLE = {"vr1": "rec1", "vr2": "rec2", "vr3": "rec3", "vr4": "rec4"}
PEOPLE = [{"roles": ["author"], "self": True}]


@pytest.fixture(autouse=True)
def _setup(retrieval_service, mock_graph_provider) -> None:  # noqa: F811
    retrieval_service.publications = MagicMock(enabled=AsyncMock(return_value=False))
    retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])
    mock_graph_provider.get_accessible_virtual_record_ids.return_value = dict(ACCESSIBLE)
    # Every enumerated record is readable here: the reader check keeps the whole map.
    mock_graph_provider.check_access = _admits(dict(ACCESSIBLE))
    mock_graph_provider.record_filter_indexes_ready = AsyncMock(return_value=True)
    mock_graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app-1"}), scope_connector_ids=frozenset({"app-1"}))
    )


def _vector_ids(vector_db) -> list | None:
    if not vector_db.filter_collection.await_args_list:
        return None
    return [c.kwargs["must"].get("virtualRecordId") for c in vector_db.filter_collection.await_args_list]


class _Seen:
    def __init__(self) -> None:
        self.refs: list[tuple[str, str | None]] = []
        self.inputs: list[dict[str, Any]] = []


def _engine(monkeypatch: pytest.MonkeyPatch, people: set[str], readable: dict[str, str] | None = None) -> _Seen:
    """The engine replaced by its contract: the vrids ``people`` match that the reader may read (``readable``), each
    decided by its record; with a caller bound, only records in it."""
    from app.core import org_context

    seen = _Seen()
    readable = dict(ACCESSIBLE) if readable is None else readable

    async def refs(_graph: Any, *, org_id: str, user_id: str, clauses: Any) -> list[dict]:  # noqa: ANN401
        seen.refs.append((user_id, org_context.bound_org_id()))
        return [{"userIds": ["u-x"], "personIds": [], "outTypes": ["AUTHOR"], "inTypes": []}]

    async def engine_input(_graph: Any, **kw: Any) -> dict[str, Any]:  # noqa: ANN401
        seen.inputs.append(kw)
        return kw

    class FakeEngine:
        def __init__(self, _graph: Any, inp: dict[str, Any], **_k: Any) -> None:  # noqa: ANN401
            self.inp = inp

        async def run(self) -> dict[str, str]:
            bound = self.inp.get("caller_copies")
            return {v: r for v, r in readable.items() if v in people and (bound is None or r in bound)}

    monkeypatch.setattr(rs, "resolve_people_refs", refs)
    monkeypatch.setattr(rs, "engine_input", engine_input)
    monkeypatch.setattr(rs, "Engine", FakeEngine)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(40))
async def test_combined_filters_never_widen(seed, retrieval_service, mock_graph_provider, mock_vector_db_service, monkeypatch) -> None:  # noqa: F811
    rng = random.Random(1000 + seed)
    universe = ["vr1", "vr2", "vr3", "vr4", "vrX", "vrY"]
    people = set(rng.sample(universe, rng.randint(0, 4)))
    tool = rng.choice([None, [], rng.sample(universe, rng.randint(1, 4))])
    entity = rng.choice([None, rng.sample(universe, rng.randint(0, 4))])
    filter_groups: dict = {"people": PEOPLE}
    if entity is not None:
        retrieval_service._entity_filter_virtual_ids = AsyncMock(return_value=(list(entity), None))
        filter_groups["entityFilters"] = {"kinds": ["person"]}
    _engine(monkeypatch, people)
    result = await retrieval_service.search_with_filters(
        queries=["q"], user_id="u1", org_id="o1", filter_groups=filter_groups, virtual_record_ids_from_tool=tool,
        knowledge_search=rng.random() < 0.5,
    )
    allowed = set(ACCESSIBLE) & people
    # An empty list names no record: it narrows to nothing, never to everything.
    if tool is not None:
        allowed &= set(tool)
    if entity is not None:
        allowed &= set(entity)
    got = _vector_ids(mock_vector_db_service)
    mock_graph_provider.get_accessible_containers.assert_not_called()
    if not allowed:
        assert got is None, (seed, got)
        assert result["status"] == Status.EMPTY_RESPONSE.value, (seed, result["status"])
    else:
        assert got, seed
        for ids in got:
            assert ids and set(ids) <= allowed, (seed, ids, allowed)


@pytest.mark.asyncio
async def test_a_delegated_people_search_admits_nothing_published(retrieval_service, mock_graph_provider, mock_vector_db_service, monkeypatch) -> None:  # noqa: F811
    publications = MagicMock()
    publications.enabled = AsyncMock(return_value=True)
    publications.principal = AsyncMock(return_value=MagicMock())
    publications.published_map = AsyncMock(return_value={"vrPUB": MagicMock()})
    retrieval_service.publications = publications

    async def copies(user_id, org_id, *_a, **_kwargs) -> dict[str, tuple[str, ...]]:
        return {"caller": {"vr1": ("rec1",), "vr2": ("rec2",)}}[user_id]

    mock_graph_provider.get_accessible_virtual_record_copies = AsyncMock(side_effect=copies)
    seen = _engine(monkeypatch, {"vr1", "vr3", "vrPUB"})
    await retrieval_service.search_with_filters(
        queries=["q"], user_id="creator", caller_user_id="caller", org_id="o1", filter_groups={"people": PEOPLE},
    )
    publications.published_map.assert_not_called()
    assert [user for user, _ in seen.refs] == ["caller"]
    assert seen.inputs[0]["caller_copies"] == frozenset({"rec1", "rec2"})
    # vr3 is the creator's but not the caller's: the caller bounds a delegated search
    assert _vector_ids(mock_vector_db_service) == [["vr1"]]


@pytest.mark.asyncio
async def test_under_a_system_scope_the_people_lookup_binds_the_search_org(retrieval_service, mock_vector_db_service, monkeypatch) -> None:  # noqa: F811
    """No user org is bound under ``system``: the lookup runs bound to the org of the search, never unbound
    (PostgreSQL would refuse) and never another org."""
    from app.core import org_context

    seen = _engine(monkeypatch, {"vr1"})
    with org_context.system("test"):
        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o-arg", filter_groups={"people": PEOPLE},
        )
    assert [org for _, org in seen.refs] == ["o-arg"]
    assert _vector_ids(mock_vector_db_service) == [["vr1"]]


@pytest.mark.asyncio
async def test_the_people_lookup_names_the_token_user_and_the_engine_reads_as_the_searchs_reader(
    retrieval_service, mock_vector_db_service, monkeypatch,  # noqa: F811
) -> None:
    """An on-behalf search reads as the agent identity for a token user. The people filter resolves ``self`` as
    the token user, and the engine reads (walk and access check) as the reader the search reads as."""
    from app.core import org_context

    seen = _engine(monkeypatch, {"vr1"})
    with org_context.system("test"):
        await retrieval_service.search_with_filters(
            queries=["q"], user_id="agent-reader", org_id="o-arg", filter_groups={"people": PEOPLE},
            people_self_user_id="token-user",
        )
    assert [user for user, _ in seen.refs] == ["token-user"]
    assert seen.inputs[0]["user_id"] == "agent-reader"
