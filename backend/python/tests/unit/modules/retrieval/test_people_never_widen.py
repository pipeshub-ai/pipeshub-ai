"""``search_with_filters`` with people, entity filters and tool ids combined never widens the vector filter.

Seeded combinations (fixed seeds, so CI is deterministic): the ids the vector query is confined to are always inside
readable ∩ people ∩ tool ids ∩ entity matches, no container is used, and nothing left reads as "no results", never
as an unfiltered search. A delegated search with people admits nothing published and names the caller as ``self``.
"""

from __future__ import annotations

import random
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.fastapi_responses import Status
from app.modules.retrieval.people_filter import PeopleScope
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
RESOLVE = "app.modules.retrieval.retrieval_service.resolve_people_scope"


@pytest.fixture(autouse=True)
def _setup(retrieval_service, mock_graph_provider) -> None:  # noqa: F811
    retrieval_service.publications = MagicMock(enabled=AsyncMock(return_value=False))
    retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])
    mock_graph_provider.get_accessible_virtual_record_ids.return_value = dict(ACCESSIBLE)
    # Every enumerated record is readable here: the reader check keeps the whole map.
    mock_graph_provider.check_access = _admits(dict(ACCESSIBLE))
    mock_graph_provider.get_accessible_containers = AsyncMock(
        return_value=AccessibleContainers(app_ids=frozenset({"app-1"}), scope_connector_ids=frozenset({"app-1"}))
    )


def _vector_ids(vector_db) -> list | None:
    if not vector_db.filter_collection.await_args_list:
        return None
    return [c.kwargs["must"].get("virtualRecordId") for c in vector_db.filter_collection.await_args_list]


def _scope(vids: set[str] | None) -> AsyncMock:
    return AsyncMock(return_value=PeopleScope(virtual_ids=None if vids is None else frozenset(vids)))


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(40))
async def test_combined_filters_never_widen(seed, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:  # noqa: F811
    rng = random.Random(1000 + seed)
    universe = ["vr1", "vr2", "vr3", "vr4", "vrX", "vrY"]
    people = set(rng.sample(universe, rng.randint(0, 4)))
    tool = rng.choice([None, [], rng.sample(universe, rng.randint(1, 4))])
    entity = rng.choice([None, rng.sample(universe, rng.randint(0, 4))])
    filter_groups: dict = {"people": PEOPLE}
    if entity is not None:
        retrieval_service._entity_filter_virtual_ids = AsyncMock(return_value=(list(entity), None))
        filter_groups["entityFilters"] = {"kinds": ["person"]}
    with patch(RESOLVE, _scope(people)):
        result = await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", filter_groups=filter_groups, virtual_record_ids_from_tool=tool,
            knowledge_search=rng.random() < 0.5,
        )
    allowed = set(ACCESSIBLE) & people
    if tool:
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
async def test_a_delegated_people_search_admits_nothing_published(retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:  # noqa: F811
    publications = MagicMock()
    publications.enabled = AsyncMock(return_value=True)
    publications.principal = AsyncMock(return_value=MagicMock())
    publications.published_map = AsyncMock(return_value={"vrPUB": MagicMock()})
    retrieval_service.publications = publications

    async def accessible(user_id, org_id, **_kwargs) -> dict[str, str]:
        return {"creator": dict(ACCESSIBLE), "caller": {"vr1": "rec1", "vr2": "rec2"}}[user_id]

    mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(side_effect=accessible)
    resolve = _scope({"vr1", "vr3", "vrPUB"})
    with patch(RESOLVE, resolve):
        await retrieval_service.search_with_filters(
            queries=["q"], user_id="creator", caller_user_id="caller", org_id="o1", filter_groups={"people": PEOPLE},
        )
    publications.published_map.assert_not_called()
    assert resolve.await_args.kwargs["user_id"] == "caller"
    # vr3 is the creator's but not the caller's: the caller bounds a delegated search
    assert _vector_ids(mock_vector_db_service) == [["vr1"]]


@pytest.mark.asyncio
async def test_under_a_system_scope_the_people_lookup_binds_the_search_org(retrieval_service, mock_vector_db_service) -> None:  # noqa: F811
    """No user org is bound under ``system``: the lookup runs bound to the org the search itself read the access map
    for, never unbound (PostgreSQL would refuse) and never another org."""
    from app.core import org_context

    seen: list[str | None] = []

    async def resolve(_graph, *, org_id, user_id, clauses, accessible, reader_user_id=None) -> PeopleScope:
        seen.append(org_context.bound_org_id())
        return PeopleScope(virtual_ids=frozenset({"vr1"}))

    with org_context.system("test"), patch(RESOLVE, resolve):
        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o-arg", filter_groups={"people": PEOPLE},
        )
    assert seen == ["o-arg"]
    assert _vector_ids(mock_vector_db_service) == [["vr1"]]


@pytest.mark.asyncio
async def test_the_people_recount_reads_as_the_searchs_reader(retrieval_service, mock_vector_db_service) -> None:  # noqa: F811
    """R2-1: an on-behalf search reads as the agent identity for a token user. The people filter gets the token user
    for ``self`` and the reader (the user the search reads as) for the recount at the scan cap."""
    from app.core import org_context

    seen: list[tuple[str, str | None]] = []

    async def resolve(_graph, *, org_id, user_id, clauses, accessible, reader_user_id=None) -> PeopleScope:
        seen.append((user_id, reader_user_id))
        return PeopleScope(virtual_ids=frozenset({"vr1"}))

    with org_context.system("test"), patch(RESOLVE, resolve):
        await retrieval_service.search_with_filters(
            queries=["q"], user_id="agent-reader", org_id="o-arg", filter_groups={"people": PEOPLE},
            people_self_user_id="token-user",
        )
    assert seen == [("token-user", "agent-reader")]
