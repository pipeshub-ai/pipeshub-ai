"""The memory index scenarios (T-5, T-5b) on the in-memory vector store; the real stores run the same class."""
from __future__ import annotations

from dataclasses import replace

import pytest

from app.modules.retrieval import degraded_notice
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
