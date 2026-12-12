"""The ratio harness's verdict, with its negative control, and the store counters on a real bounded build."""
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
    assert out == {"cpu_ratio": 1.5, "wall_ratio": 2.5, "store_calls_per_block": 200.0, "table_calls_per_block": 200.0, "faults_per_block": 3.0,
                   "rows_writes_after_scan": 0, "union_steps_per_block": 1.5}


class _Headroom:
    def available(self) -> int:
        return 24_000


async def _bounded(files: dict, directory: str, unit: int, *, budgeted: bool = True):  # noqa: ANN202
    graph = FakeGraphProvider()
    await project(graph, files)
    store = ScratchStore(directory, 2_000)
    try:
        result = await build_partitioned_edges(
            graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph, batch_files=unit,
            partition_files=unit, scratch=store,
            budget=BuildBudget(source=_Headroom(), share=0.5, floor_bytes=1) if budgeted else None)
    finally:
        store.close()
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("family", sorted(set(GENERATORS) - {"govote"}))
async def test_no_row_is_written_after_the_scan(family, tmp_path) -> None:
    """The unit's facts sit beside the rows (pinned), so the rows table is write-once after the scan."""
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
    """Repo-wide memos live for the build, so the passes over the file table are a few per build, not one per unit."""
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
    """The partition working set (distinct keys each unit asked for) is counted, not the reads."""
    monkeypatch.setenv("CODE_GRAPH_TRACK_DISTINCT", "1")
    files = _c_world(40)
    one = await _bounded(files, str(tmp_path), 200, budgeted=False)       # one unit
    many = await _bounded(files, str(tmp_path), 1, budgeted=False)        # a unit per file
    assert one.store["distinct"] > 0
    assert many.store["distinct"] > one.store["distinct"], "keys the units share are counted once per unit"
    assert one.store["reads"] >= one.store["distinct"]
    monkeypatch.delenv("CODE_GRAPH_TRACK_DISTINCT")
    assert "distinct" not in (await _bounded(files, str(tmp_path), 200, budgeted=False)).store


@pytest.mark.asyncio
async def test_a_unit_collects_the_young_generations_only_until_the_ceiling_is_near(tmp_path, monkeypatch) -> None:
    """A full collection per unit walked the whole repo-sized heap (18 % of a 400k build)."""
    import gc

    from app.modules.code_graph import partitioned_build
    full: list[int] = []
    young: list[int] = []
    real = gc.collect
    froze: list[int] = []

    def spy(generation=2):  # noqa: ANN202
        (full if generation == 2 else young).append(generation)
        return real(generation)

    monkeypatch.setattr(partitioned_build.gc, "collect", spy)
    monkeypatch.setattr(partitioned_build.gc, "freeze", lambda: froze.append(1))
    monkeypatch.setattr(partitioned_build.time, "monotonic", iter(range(0, 10**6, 10)).__next__)   # every unit is past the interval
    partitioned_build._last_release[0] = -1e9
    result = await _bounded(_c_world(40), str(tmp_path), 4, budgeted=False)
    assert result.edges_written and froze == [1]
    assert len(full) == 1, "one full collection, before the freeze"
    assert len(young) >= 5, "every unit collected the young generations"
    assert gc.get_freeze_count() == 0, "the collector's view is restored when the build ends"


def _mixed_world() -> dict[str, str]:
    """Every language family in one repository (a path prefix each), plus a C tree: Python, TypeScript, Go, Rust, Java, C#, PHP, C."""
    files: dict[str, str] = {}
    for family in ("py", "ts", "go", "rust", "java", "cs", "php", "c"):
        for path, text in GENERATORS[family](random.Random(7703)).items():
            files[f"{family}/{path}"] = text
    files.update({f"cc/{path}": text for path, text in _c_world(30).items()})
    return files


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", [400, 16, 1])
async def test_passes_over_the_file_table_stay_within_two_per_file_in_a_mixed_language_repo(unit, tmp_path) -> None:
    """The memo split was tested with C only; Python's top-level names, Rust's crates, C#'s and PHP's namespaces and
    Go's packages each read the file table too, and none may read it again per unit."""
    files = _mixed_world()
    before = _UnionSet.steps
    await _bounded(files, str(tmp_path), unit, budgeted=False)
    steps = _UnionSet.steps - before
    assert steps <= 2 * len(files), f"{steps} file-table steps for {len(files)} files in units of {unit}"


def _static_call_world(files: int = 20, functions: int = 40) -> dict[str, str]:
    """Each file defines a class and calls it by name from many functions: a receiver with no import binding, so the ladder looks
    among the file's own blocks for a type of that name (the scan of a record's blocks that item 2's first version left on rows)."""
    out = {}
    for m in range(files):
        body = [f"class Helper{m}:\n    def go(self):\n        return {m}\n"]
        body += [f"def fn{k}(x):\n    return Helper{m}.go() + Helper{m}.go() + x\n" for k in range(functions)]
        out[f"pkg/m{m:02d}.py"] = "\n\n".join(body)
    return out


@pytest.mark.asyncio
async def test_a_receiver_looked_up_among_a_files_blocks_does_not_read_a_row_per_block(tmp_path) -> None:
    """The type test of the file's blocks ran on every block (a lookup of the row each), a read per block per call.
    Gate: type tests that had to read a row stay within two per block of the build (one per matching call), not one per block per call (36,000 here before)."""
    from app.modules.code_graph.symbol_index import KindFlag
    files = _static_call_world()
    KindFlag.answered_by_candidate = KindFlag.answered_by_row = 0
    result = await _bounded(files, str(tmp_path), 4, budgeted=False)
    assert result.edges_written >= len(files) * 40, "the world must resolve its calls for the test to mean anything"
    assert KindFlag.answered_by_row <= 2 * result.blocks, f"{KindFlag.answered_by_row} row reads for {result.blocks} blocks"


def test_the_tier_gates_fail_what_they_are_meant_to_fail() -> None:
    from tests.perf.code_graph_build.ratio import tier_problems
    good = {"table_writes_in_units": 0, "table_calls_per_block": 60.0, "absence_control_changes_digest": True}
    assert tier_problems(good, 427.0) == []
    assert tier_problems({**good, "table_writes_in_units": 3}, 427.0)
    assert tier_problems({**good, "table_calls_per_block": 65.0}, 427.0), "0.15 x 427 = 64.05"
    assert tier_problems({**good, "table_calls_per_block": 65.0}, 0.0) == [], "not gated without a baseline"
    assert tier_problems({**good, "absence_control_changes_digest": False}, 427.0)


def test_the_verdict_gates_the_ratio_without_the_control_and_gates_the_unbounded_cache() -> None:
    """A run without the one-entry-cache control used to pass at any ratio, and nothing held the unbounded-cache run."""
    assert any("2.87" in p for p in verdict({"cpu_ratio": 2.87, "rows_writes_after_scan": 0}, None, 2.0))
    assert verdict({"cpu_ratio": 1.9, "rows_writes_after_scan": 0}, None, 2.0) == []
    assert any("unbounded-cache" in p for p in verdict({"cpu_ratio": 1.9, "rows_writes_after_scan": 0}, None, 2.0, perfect_cache=2.05))
    assert verdict({"cpu_ratio": 1.9, "rows_writes_after_scan": 0}, None, 2.0, perfect_cache=1.76) == []


def test_a_small_corpus_is_given_the_least_headroom_a_build_is_admitted_with() -> None:
    from tests.perf.code_graph_build.ratio import headroom_mb
    assert headroom_mb(10_194, 0.8) == 128, "567 Go files asked for 98 MB and were refused (admission wants twice the 64 MiB floor)"
    assert headroom_mb(400_006, 0.8) == 3663


@pytest.mark.asyncio
async def test_a_build_ending_does_not_thaw_the_collector_for_one_still_running() -> None:
    """Two builds in one process share gc.freeze: the first to end used to unfreeze what the second's units still depend on."""
    import asyncio
    import gc

    from app.modules.code_graph import partitioned_build as pb
    gc.unfreeze()
    one_in, two_in, release_one, release_two = asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def build(entered: asyncio.Event, release: asyncio.Event) -> None:
        try:
            pb._freeze()
            entered.set()
            await release.wait()
        finally:
            pb._thaw()

    first = asyncio.create_task(build(one_in, release_one))
    second = asyncio.create_task(build(two_in, release_two))
    await one_in.wait()
    await two_in.wait()
    assert gc.get_freeze_count() > 0
    release_one.set()
    await first
    assert gc.get_freeze_count() > 0, "the first build's end thawed the second's freeze"
    release_two.set()
    await second
    assert gc.get_freeze_count() == 0
