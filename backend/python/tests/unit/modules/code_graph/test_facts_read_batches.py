"""The facts of the re-resolved files are read in batches that start small and follow how many facts a batch really held."""
import pytest

from app.modules.code_graph import edge_builder as eb

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import project

FILES = {f"f{i:02d}.py": f"def f{i}():\n    return g{i}()\n\ndef g{i}():\n    return {i}\n" for i in range(40)}


class _Spy:
    def __init__(self, graph) -> None:
        self.graph, self.sizes = graph, []

    async def load(self, org_id, record_ids) -> dict:
        self.sizes.append(len(record_ids))
        return await self.graph.load(org_id, record_ids)


async def _sizes(monkeypatch, facts_limit: int) -> list[int]:
    monkeypatch.setattr(eb, "_FACT_BATCH_FACTS", facts_limit)
    graph = FakeGraphProvider()
    await project(graph, FILES)
    spy = _Spy(graph)
    await eb.build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None, facts_source=spy)
    return spy.sizes


@pytest.mark.asyncio
async def test_light_batches_double_up_to_the_batch_size(monkeypatch) -> None:
    sizes = await _sizes(monkeypatch, 10**9)
    assert sizes[:2] == [8, 16] and sum(sizes) == len(FILES), sizes


@pytest.mark.asyncio
async def test_a_batch_that_held_many_facts_halves_the_next_one(monkeypatch) -> None:
    sizes = await _sizes(monkeypatch, 0)
    assert sizes[:3] == [8, 4, 2] and max(sizes[1:]) <= 4 and sum(sizes) == len(FILES), sizes
