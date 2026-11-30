"""The reservation a build takes is a ceiling on how far the process grows (G-43).

A synthetic repo whose resident index would need far more than the reservation is built through the runner's own path
(``build_repo_edges``) with a small budget; tracemalloc watches the process while it runs. The growth must stay within
the reservation, and the edges must still be the ones the in-memory build writes.

The property is about the ratio of growth to reservation, not the size of the repo, so the unit tests use a world of a few
seconds (the unit tier runs under coverage, which multiplies a traced build several times over). The same check at full size
(3,400 modules, a 128 MiB reservation, 32 MiB of fixed overhead allowed) is ``tests/perf/code_graph_build/ceiling_full.py``.
"""
import tracemalloc

import pytest

from app.modules.code_graph.bounded_build import build_repo_edges
from app.modules.code_graph.build_budget import BuildBudget

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import edge_rows, project, whole_build

MIB = 1 << 20
HEADROOM_MIB = 24       # the build reserves half of it
# What a build holds outside the reservation however small it is: measured at 0-3 MiB on this world (25-30 MiB on the full-size
# one, whose scan pages and record order are larger), so the bounds are a share of the reservation plus a little.
OVER = 1.10           # a build within its reservation grew by no more than this much of it
OVERRUN = 1.15        # the control (no ceiling) grew by more than this much of it
SLACK_MIB = 0.5


def _world(modules: int = 300, functions: int = 12) -> dict[str, str]:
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


async def _grown(tmp_path, modules: int | None = None, headroom_mib: int | None = None) -> tuple[int, int, FakeGraphProvider, dict]:
    files = _world(modules) if modules else _world()
    graph = FakeGraphProvider()
    await project(graph, files)
    oracle = FakeGraphProvider()
    await project(oracle, files)
    want = await whole_build(oracle)
    del oracle

    budget = BuildBudget(source=_Headroom((headroom_mib or HEADROOM_MIB) * MIB), share=0.5, floor_bytes=8 * MIB)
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
async def test_a_build_with_a_small_reservation_grows_the_process_by_no_more_than_it(tmp_path) -> None:
    grew, reservation, graph, want = await _grown(tmp_path)
    assert grew <= reservation * OVER + SLACK_MIB * MIB, (
        f"grew {grew / MIB:.1f} MiB against a {reservation / MIB:.0f} MiB reservation (allowed {OVER}x + {SLACK_MIB} MiB)")
    assert edge_rows(graph) == want


@pytest.mark.asyncio
async def test_without_the_ceiling_the_same_build_overruns_it(tmp_path, monkeypatch) -> None:
    """Negative control: units sized from the facts alone (no room check, whole reservation per unit) and tables that may
    hold the whole reservation each (a hot tier that is not bounded by its share) overrun."""
    from app.modules.code_graph import bounded_build, partitioned_build
    monkeypatch.setattr(bounded_build, "_UNIT_FRACTION", 50.0)
    monkeypatch.setattr(bounded_build, "_CACHE_FRACTION", 50.0)
    monkeypatch.setattr(partitioned_build, "process_rss", lambda: 0)
    grew, reservation, _, _ = await _grown(tmp_path)
    assert grew > reservation * OVERRUN, "the build stayed inside the reservation without the ceiling: the test cannot see it"
