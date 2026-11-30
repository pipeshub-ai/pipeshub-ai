"""The reservation a build takes is a ceiling on how far the process grows (G-43).

A synthetic repo whose resident index would need far more than the reservation is built through the runner's own path
(``build_repo_edges``) with a small budget; a sampler watches the process while it runs. The growth must stay within
the reservation, and the edges must still be the ones the in-memory build writes.
"""
import tracemalloc

import pytest

from app.modules.code_graph.bounded_build import build_repo_edges
from app.modules.code_graph.build_budget import BuildBudget

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import edge_rows, project, whole_build

MIB = 1 << 20
HEADROOM_MIB = 256      # the build reserves half of it
# What a build holds outside the reservation however small it is (the scan's page buffers, the record order, the import
# tables, the interpreter's own bookkeeping): measured at 25-30 MiB on this world, independent of the reservation.
FIXED_MIB = 32


def _world(modules: int = 3400, functions: int = 12) -> dict[str, str]:
    files = {}
    for m in range(modules):
        body = []
        imports = f"from pkg{(m + 1) % modules}.mod import f0 as g\n"
        for k in range(functions):
            body.append(f"def f{k}(x):\n    y = f{(k + 1) % functions}(x)\n    return g(y) + {k}\n")  # noqa: PERF401
        files[f"pkg{m}/mod.py"] = imports + "\n\n".join(body)
    return files


class _Headroom:
    def __init__(self, free: int) -> None:
        self.free = free

    def available(self) -> int:
        return self.free


async def _grown(tmp_path) -> tuple[int, int, FakeGraphProvider, dict]:
    files = _world()
    graph = FakeGraphProvider()
    await project(graph, files)
    oracle = FakeGraphProvider()
    await project(oracle, files)
    want = await whole_build(oracle)
    del oracle

    budget = BuildBudget(source=_Headroom(HEADROOM_MIB * MIB), share=0.5, floor_bytes=8 * MIB)
    # Python's own allocations, measured exactly: process RSS keeps what the oracle build above freed, and would
    # show no growth for a build that fits in memory the interpreter already holds.
    tracemalloc.start()
    tracemalloc.reset_peak()
    base = tracemalloc.get_traced_memory()[0]
    try:
        await build_repo_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None,
                               deleted_names=set(), facts_source=graph, budget=budget, directory=str(tmp_path))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return peak - base, budget.reservation, graph, want


@pytest.mark.asyncio
@pytest.mark.timeout(600)
async def test_a_build_with_a_small_reservation_grows_the_process_by_no_more_than_it(tmp_path) -> None:
    grew, reservation, graph, want = await _grown(tmp_path)
    assert grew <= reservation + FIXED_MIB * MIB, (
        f"grew {grew / MIB:.0f} MiB past the {reservation / MIB:.0f} MiB reservation (+{FIXED_MIB} MiB fixed)")
    assert edge_rows(graph) == want


@pytest.mark.asyncio
@pytest.mark.timeout(600)
async def test_without_the_ceiling_the_same_build_overruns_it(tmp_path, monkeypatch) -> None:
    """Negative control: units sized from the facts alone (no room check, whole reservation per unit) and tables that may
    hold the whole reservation each (a hot tier that is not bounded by its share) overrun."""
    from app.modules.code_graph import bounded_build, partitioned_build
    monkeypatch.setattr(bounded_build, "_UNIT_FRACTION", 50.0)
    monkeypatch.setattr(bounded_build, "_CACHE_FRACTION", 50.0)
    monkeypatch.setattr(partitioned_build, "process_rss", lambda: 0)
    grew, reservation, _, _ = await _grown(tmp_path)
    assert grew > reservation + FIXED_MIB * MIB, "the build stayed inside the reservation without the ceiling: the test cannot see it"
