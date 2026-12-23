"""The memory index scenarios (T-5, T-5b) on the in-memory vector store; the real stores run the same class."""
from __future__ import annotations

import pytest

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
