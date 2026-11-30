"""TC-10 (G-43 S0): the ratio harness's verdict, with its negative control, and S1's counters on a real bounded build."""
import random

import pytest

from app.modules.code_graph.build_budget import BuildBudget
from app.modules.code_graph.edge_builder import _UnionSet
from app.modules.code_graph.partitioned_build import build_partitioned_edges
from app.modules.code_graph.symbol_store import ScratchStore
from tests.perf.code_graph_build.ratio import ratios, verdict

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import GENERATORS, project

GOOD = {"cpu_ratio": 1.8, "rows_writes_after_scan": 0}
BAD = {"cpu_ratio": 9.0, "rows_writes_after_scan": 0}


def test_the_verdict_passes_a_real_run_that_a_crippled_store_fails() -> None:
    assert verdict(GOOD, BAD, 2.0) == []


def test_the_verdict_fails_when_the_control_passes_too() -> None:
    """The negative control: a gate that a one-entry cache also passes measures nothing."""
    assert any("measures nothing" in p for p in verdict(GOOD, {"cpu_ratio": 1.7, "rows_writes_after_scan": 0}, 2.0))


def test_the_verdict_fails_a_slow_run_and_a_row_write_after_the_scan() -> None:
    problems = verdict({"cpu_ratio": 2.6, "rows_writes_after_scan": 3}, BAD, 2.0)
    assert len(problems) == 2


def test_ratios_name_the_gates() -> None:
    out = ratios({"cpu_s": 10, "wall_s": 12, "blocks": 100},
                 {"cpu_s": 15, "wall_s": 30, "blocks": 100, "store": {"reads": 20_000, "faults": 300, "rows_late_sets": 0},
                  "union_steps": 150})
    assert out == {"cpu_ratio": 1.5, "wall_ratio": 2.5, "store_calls_per_block": 200.0, "faults_per_block": 3.0,
                   "rows_writes_after_scan": 0, "union_steps_per_block": 1.5}


class _Headroom:
    def available(self) -> int:
        return 24_000


async def _bounded(files: dict, directory: str, unit: int):  # noqa: ANN202
    graph = FakeGraphProvider()
    await project(graph, files)
    store = ScratchStore(directory, 2_000)
    try:
        result = await build_partitioned_edges(
            graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph, batch_files=unit,
            partition_files=unit, scratch=store, budget=BuildBudget(source=_Headroom(), share=0.5, floor_bytes=1))
    finally:
        store.close()
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("family", sorted(set(GENERATORS) - {"govote"}))
async def test_no_row_is_written_after_the_scan(family, tmp_path) -> None:
    """S1: the unit's facts sit beside the rows (pinned), so the rows table is write-once after the scan."""
    result = await _bounded(GENERATORS[family](random.Random(8810)), str(tmp_path), 2)
    assert result.store["rows_late_sets"] == 0
    assert result.store["reads"] > 0


def _c_world(n: int) -> dict[str, str]:
    files = {"inc/common.h": "int shared(int x);\n"}
    for k in range(n):
        files[f"src/f{k:03d}.c"] = f'#include "inc/common.h"\n#include "inc/h{k % 7}.h"\nint f{k}(int x) {{ return shared(x) + h{k % 7}(x); }}\n'
    for k in range(7):
        files[f"inc/h{k}.h"] = f"int h{k}(int x);\n"
    return files


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", [200, 16, 1])
async def test_passes_over_the_file_table_do_not_grow_with_the_number_of_units(unit, tmp_path) -> None:
    """R1-6: repo-wide memos live for the build, so the passes over the file table are a few per build, not one per unit."""
    files = _c_world(48)
    before = _UnionSet.steps
    await _bounded(files, str(tmp_path), unit)
    steps = _UnionSet.steps - before
    assert steps <= 2 * len(files), f"{steps} file-table steps for {len(files)} files in units of {unit}"


def test_the_headroom_follows_the_products_rule_and_is_recorded() -> None:
    from tests.perf.code_graph_build.ratio import headroom_mb
    # reservation = half the headroom; the in-process estimate is blocks x 5,000 B x 1.2
    assert headroom_mb(100_000, 0.8) == int(100_000 * 6_000 * 0.8 * 2 / (1 << 20)) + 1
    assert headroom_mb(400_000, 0.4) < headroom_mb(400_000, 0.8) < headroom_mb(800_000, 0.8)


@pytest.mark.asyncio
async def test_the_distinct_key_count_is_per_unit_and_resets_between_units(tmp_path, monkeypatch) -> None:
    """S2 item 5: the partition working set (distinct keys each unit asked for) is counted, not the reads."""
    monkeypatch.setenv("CODE_GRAPH_TRACK_DISTINCT", "1")
    files = _c_world(40)
    one = await _bounded(files, str(tmp_path), 200)       # one unit
    many = await _bounded(files, str(tmp_path), 1)        # a unit per file
    assert one.store["distinct"] > 0
    assert many.store["distinct"] > one.store["distinct"], "keys the units share are counted once per unit"
    assert one.store["reads"] >= one.store["distinct"]
    monkeypatch.delenv("CODE_GRAPH_TRACK_DISTINCT")
    assert "distinct" not in (await _bounded(files, str(tmp_path), 200)).store
