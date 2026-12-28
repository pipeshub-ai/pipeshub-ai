"""The memory index scenarios (T-5, T-5b) on the in-memory vector store; the real stores run the same class."""
from __future__ import annotations

from dataclasses import replace

import pytest

from app.modules.retrieval import degraded_notice
from app.services.vector_db.redis.errors import IndexBackfilling
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.memory_index_contract import (
    MemoryIndexContract,
    MemorySearchContract,
)


class TestInMemory(MemoryIndexContract, MemorySearchContract):
    @pytest.fixture
    def vector_service(self) -> InMemoryVectorDBService:
        return InMemoryVectorDBService()


async def test_ow17_a_part_missing_one_of_its_span_points_is_projected_again_by_the_reconcile() -> None:
    """A part whose points are not all there (a write cut short) is not current: the reconcile writes it again."""
    from app.core.org_context import for_org
    from tests.support.memory_index_contract import PERSON, World

    service = InMemoryVectorDBService()
    world = World(service, "in-memory")
    world.authority.put(world.org, world.item(PERSON, 1, spans=((0, 4), (5, 6), (7, 9))))
    await world.run(world.projector().catch_up(world.org, PERSON))
    stored = service._points(world.index.collection)
    del stored[next(i for i, p in stored.items() if p.payload["metadata"]["spanStart"] == 5)]
    with for_org(world.org, job="test"):
        [held] = await world.index.indexed(world.org, PERSON)
    assert held.version == ""  # incomplete: never vouched for as v1
    world.clock[0] += 7200
    result = await world.run(world.projector().reconcile(world.org, PERSON))
    assert (result.complete, result.projected) == (True, 1)
    assert len(await world.points(PERSON, "item-1")) == 3


class _PartialStore(InMemoryVectorDBService):
    """A store that answers a search from part of it: it notes the request (``note``), flags its hits (``flag``), and may lose
    every hit (``empty``), as OpenSearch does when shards fail and Redis when a leg is cut."""

    def __init__(self) -> None:
        super().__init__()
        self.note = self.flag = self.empty = False

    async def query_nearest_points(self, collection_name, requests):  # noqa: ANN202
        answers = await super().query_nearest_points(collection_name, requests)
        if self.note:
            degraded_notice.note("partial")
        if self.empty:
            return [[] for _ in answers]
        return [[replace(r, degraded="partial") for r in a] if self.flag else a for a in answers]


@pytest.mark.parametrize(("note", "flag", "empty", "outcome"), [
    (True, False, True, "incomplete"),       # no hit survived: never ``none``
    (False, True, False, "results"),         # flagged hits: results that say they are partial
    (True, True, False, "results"),
])
async def test_v14_a_search_the_store_answered_in_part_says_so(note: bool, flag: bool, empty: bool, outcome: str) -> None:
    from app.core.org_context import for_org
    from app.modules.memory_index.search import MemorySearch
    from tests.support.memory_index_contract import PERSON, World, logger

    service = _PartialStore()
    world = World(service, "in-memory")
    world.authority.put(world.org, world.item(PERSON, 1))
    await world.run(world.projector().catch_up(world.org, PERSON))
    service.note, service.flag, service.empty = note, flag, empty
    with for_org(world.org, job="test"):
        answer = await MemorySearch(world.index, world.embedder, logger).search(
            world.org, PERSON, "line 1 v1", authority_seq=world.authority.head(world.org, PERSON))
    assert (answer.outcome.value, answer.reasons) == (outcome, ("search_partial",))
    assert len(answer.items) == (0 if empty else 1)


class _PeriodNotReadyStore(InMemoryVectorDBService):
    """A store whose index cannot answer a range yet, as Redis while it fills a field added to an index that held points."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse_all = False

    async def query_nearest_points(self, collection_name, requests):  # noqa: ANN202
        if self.refuse_all or any(c.is_range() for r in requests for c in r.filter.must):
            raise IndexBackfilling(collection_name, 0.4)
        return await super().query_nearest_points(collection_name, requests)


async def test_v14_a_period_the_store_cannot_filter_by_yet_is_answered_from_the_parts_own_times() -> None:
    """The period's parts still come first and the rest are marked, and the answer says the index is not ready; never ``none``."""
    from app.core.org_context import for_org
    from app.modules.memory_index.index import SaidRange
    from app.modules.memory_index.search import MemorySearch
    from tests.support.memory_index_contract import PERSON, SAID_AT_MS, World, logger

    service = _PeriodNotReadyStore()
    world = World(service, "in-memory")
    for n in range(1, 31):
        world.authority.put(world.org, world.item(PERSON, n))  # said at SAID_AT_MS + n
    await world.run(world.projector().catch_up(world.org, PERSON))
    search = MemorySearch(world.index, world.embedder, logger)
    head = world.authority.head(world.org, PERSON)
    with for_org(world.org, job="test"):
        answer = await search.search(world.org, PERSON, "line", authority_seq=head, limit=3, said=SaidRange(SAID_AT_MS + 7, SAID_AT_MS + 9))
        empty = await search.search(world.org, PERSON, "line", authority_seq=head, limit=3, kinds=["claim"], said=SaidRange(SAID_AT_MS + 7, SAID_AT_MS + 9))
        service.refuse_all = True
        with pytest.raises(IndexBackfilling):  # nothing to leave out: a search without a period is not answered as an empty one
            await search.search(world.org, PERSON, "line", authority_seq=head, limit=3)
    assert (answer.outcome.value, answer.reasons) == ("results", ("index_rebuilding",))
    assert sorted(f.hit.part_id for f in answer.items if not f.outside_period) == ["item-7", "item-8"]
    assert [f.outside_period for f in answer.items] == [False, False, True]
    assert (empty.outcome.value, empty.reasons, empty.items) == ("incomplete", ("index_rebuilding",), ())


class _LexicalLegFails(InMemoryVectorDBService):
    """A store whose lexical leg (a request without a dense query) fails with ``error``."""

    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error = error

    async def query_nearest_points(self, collection_name, requests):  # noqa: ANN202
        if any(r.dense_query is None for r in requests):
            raise self.error
        return await super().query_nearest_points(collection_name, requests)


async def test_b1_a_lexical_leg_out_of_time_keeps_the_dense_hits_and_names_the_missing_leg() -> None:
    from app.core.org_context import for_org
    from app.modules.memory_index.search import MemorySearch, SearchOutcome
    from tests.support.memory_index_contract import PERSON, World, logger

    service = _LexicalLegFails(TimeoutError("lexical leg out of time"))
    world = World(service, "in-memory")
    world.authority.put(world.org, world.item(PERSON, 1))
    await world.run(world.projector().catch_up(world.org, PERSON))
    with for_org(world.org, job="test"):
        answer = await MemorySearch(world.index, world.embedder, logger).search(
            world.org, PERSON, "line 1 v1", authority_seq=world.authority.head(world.org, PERSON))
    assert (answer.outcome, answer.reasons) == (SearchOutcome.RESULTS, ("lexical_unavailable",))
    assert [f.hit.part_id for f in answer.items] == ["item-1"]


async def test_b1_a_lexical_leg_that_lost_the_store_fails_the_search() -> None:
    from app.core.org_context import for_org
    from app.modules.memory_index.search import MemorySearch
    from tests.support.memory_index_contract import PERSON, World, logger

    service = _LexicalLegFails(ConnectionError("store gone"))
    world = World(service, "in-memory")
    world.authority.put(world.org, world.item(PERSON, 1))
    await world.run(world.projector().catch_up(world.org, PERSON))
    with for_org(world.org, job="test"), pytest.raises(ConnectionError):
        await MemorySearch(world.index, world.embedder, logger).search(
            world.org, PERSON, "line 1 v1", authority_seq=world.authority.head(world.org, PERSON))
