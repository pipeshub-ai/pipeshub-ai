"""The reservation a build takes is a ceiling on how far the process grows.

A synthetic repo whose resident index would need far more than the reservation is built through the runner's own path
(``build_repo_edges``) with a small budget; tracemalloc watches the process while it runs. The growth must stay within
the reservation, and the edges must still be the ones the in-memory build writes.

The property is about the ratio of growth to reservation, not the size of the repo, so the unit tests use a small world: 220 modules against
a 10 MiB reservation, which the resident index would exceed by a third. The traced build runs in its own process (``ceiling_driver.py``), not
under the unit tier's coverage: coverage's line tracer stacks with tracemalloc and made the same build minutes-slow on a loaded runner. The
same check at full size (3,400 modules, a 128 MiB reservation, 32 MiB of fixed overhead allowed) is ``tests/perf/code_graph_build/ceiling_full.py``.
"""
import json
import os
import subprocess
import sys
import tracemalloc
from pathlib import Path

from app.modules.code_graph.bounded_build import build_repo_edges
from app.modules.code_graph.build_budget import BuildBudget

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import project, whole_build

MIB = 1 << 20
HEADROOM_MIB = 20       # the build reserves half of it
MODULES = 220
# What a build holds outside the reservation however small it is: measured at 0-3 MiB on this world (25-30 MiB on the full-size
# one, whose scan pages and record order are larger), so the bounds are a share of the reservation plus a little.
OVER = 1.10           # a build within its reservation grew by no more than this much of it
OVERRUN = 1.15        # the control (no ceiling) grew by more than this much of it
SLACK_MIB = 0.5


def _world(modules: int = MODULES, functions: int = 12) -> dict[str, str]:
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


BACKEND_PYTHON = Path(__file__).resolve().parents[4]


def _measured(tmp_path: Path, *, control: bool = False) -> dict:
    """The build of ``ceiling_driver`` in a process that coverage does not measure: its growth, its reservation, and whether its edges are the oracle's."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COV_CORE", "COVERAGE"))}
    args = [sys.executable, "-m", "tests.unit.modules.code_graph.ceiling_driver", str(MODULES), str(HEADROOM_MIB), str(tmp_path)]
    done = subprocess.run([*args, *(["--control"] if control else [])], cwd=BACKEND_PYTHON, env=env, capture_output=True, text=True, timeout=300, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_a_build_with_a_small_reservation_grows_the_process_by_no_more_than_it(tmp_path) -> None:
    got = _measured(tmp_path)
    grew, reservation = got["grew"], got["reservation"]
    assert grew <= reservation * OVER + SLACK_MIB * MIB, (
        f"grew {grew / MIB:.1f} MiB against a {reservation / MIB:.0f} MiB reservation (allowed {OVER}x + {SLACK_MIB} MiB)")
    assert got["edges_equal"]


def test_without_the_ceiling_the_same_build_overruns_it(tmp_path) -> None:
    """Negative control: units sized from the facts alone (no room check, whole reservation per unit) and tables that may
    hold the whole reservation each (a hot tier that is not bounded by its share) overrun."""
    got = _measured(tmp_path, control=True)
    assert got["grew"] > got["reservation"] * OVERRUN, "the build stayed inside the reservation without the ceiling: the test cannot see it"
