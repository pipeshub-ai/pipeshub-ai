"""A file whose facts do not fit a unit is split block by block, never skipped.

The world: one generated file at the parser's own maximum of calls, and files that read it. The
bounded build used to skip the file (and with it every file reading it) and write no edge at all.
"""

import random

import pytest

from app.modules.code_graph import bounded_build
from app.modules.code_graph.build_budget import BuildBudget
from app.modules.code_graph.partitioned_build import build_partitioned_edges

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import (
    GENERATORS,
    edge_rows,
    prepass_problems,
    project,
    whole_build,
)

MIB = 1 << 20


class _Headroom:
    def __init__(self, free: int) -> None:
        self.free = free

    def available(self) -> int:
        return self.free


def _world(functions: int = 500, calls: int = 40, readers: int = 20) -> dict[str, str]:
    files = {"gen/huge.py": "\n\n".join(
        f"def h{k}(x):\n    return " + " + ".join(f"h{(k * 31 + j) % functions}(x)" for j in range(calls)) + "\n"
        for k in range(functions))}
    for m in range(readers):
        names = [f"h{k}" for k in range(m, functions, 17)]
        files[f"use/u{m}.py"] = "from gen.huge import " + ", ".join(names) + \
            "\n\ndef go(x):\n    return " + " + ".join(f"{nm}(x)" for nm in names) + "\n"
    return files


async def _bounded(files, tmp_path, headroom_mib: int, monkeypatch):  # noqa: ANN202
    graph = FakeGraphProvider()
    await project(graph, files)
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1_000 * MIB)       # the estimate says: not in process
    budget = BuildBudget(source=_Headroom(headroom_mib * MIB), share=0.5, floor_bytes=1 * MIB)
    result = await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None, deleted_names=set(),
        facts_source=graph, budget=budget, directory=str(tmp_path))
    return graph, result, budget


@pytest.mark.asyncio
@pytest.mark.parametrize("headroom_mib", [16, 32, 512])
async def test_a_fact_heavy_file_is_built_and_its_readers_keep_every_edge(tmp_path, monkeypatch, headroom_mib) -> None:
    files = _world()
    oracle = FakeGraphProvider()
    await project(oracle, files)
    want = await whole_build(oracle)
    graph, result, budget = await _bounded(files, tmp_path, headroom_mib, monkeypatch)
    assert result.skipped_files == [], "no file may be skipped for its size"
    assert edge_rows(graph) == want
    assert result.edges_written >= len(want)
    assert len(want) > 10_000, "the world must be fact-heavy for the test to mean anything"


@pytest.mark.asyncio
async def test_a_build_with_nothing_skipped_leaves_no_file_owed(tmp_path, monkeypatch) -> None:
    graph, result, _ = await _bounded(_world(functions=60, readers=4), tmp_path, 16, monkeypatch)
    assert result.skipped_files == [] and result.facts_missing == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("family", sorted(set(GENERATORS) - {"govote"}))
@pytest.mark.parametrize("seed", [8801, 8802])
async def test_every_file_split_into_groups_of_blocks_writes_the_whole_builds_edges(family, seed, tmp_path, monkeypatch) -> None:
    """A 12 KB unit makes most files bigger than it: each is resolved a few blocks at a time."""
    from app.modules.code_graph import partitioned_build
    real, steps = partitioned_build.giant_steps, []

    def spy(index, record_id, facts_per_step):  # noqa: ANN202
        steps.append(real(index, record_id, 1))          # one fact per step: as small as a group can be
        return steps[-1]

    monkeypatch.setattr(partitioned_build, "giant_steps", spy)
    budget = BuildBudget(source=_Headroom(8_000), share=0.5, floor_bytes=1)
    problems = await prepass_problems(family, seed, 3, 2, str(tmp_path), budget=budget)
    assert not problems, "\n".join(problems)
    assert steps, "no file was split: the test would pass without the group mode"


@pytest.mark.asyncio
@pytest.mark.timeout(600)
async def test_a_fact_heavy_file_costs_the_reservation_plus_its_own_facts_and_no_more(tmp_path, monkeypatch) -> None:
    """The floor of a build is one file's facts (a blob is read whole); past it the working state stays in the reservation."""
    import tracemalloc

    from app.modules.code_graph.facts_source import facts_from_blob_record
    from app.modules.code_graph.symbol_store import live_size
    files = _world()
    graph = FakeGraphProvider()
    await project(graph, files)
    facts = facts_from_blob_record("r000", graph.blobs["r000"])           # gen/huge.py sorts first among the files
    one_file = live_size(facts.pending_edges)
    assert one_file > 8 * MIB, "the file must be bigger than the reservation for the test to mean anything"
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1_000 * MIB)
    budget = BuildBudget(source=_Headroom(16 * MIB), share=0.5, floor_bytes=1 * MIB)
    tracemalloc.start()
    tracemalloc.reset_peak()
    base = tracemalloc.get_traced_memory()[0]
    try:
        await bounded_build.build_repo_edges(
            graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None, deleted_names=set(),
            facts_source=graph, budget=budget, directory=str(tmp_path))
        grew = tracemalloc.get_traced_memory()[1] - base
    finally:
        tracemalloc.stop()
    assert grew <= budget.reservation + 32 * MIB + 2 * one_file, (
        f"grew {grew / MIB:.0f} MiB: reservation {budget.reservation / MIB:.0f} + 32 fixed + 2 x {one_file / MIB:.0f} (the file's facts)")


@pytest.mark.asyncio
async def test_near_the_ceiling_small_files_are_not_split_into_steps(tmp_path, monkeypatch) -> None:
    """RSS sits at the ceiling (the allocator keeps what it freed): the unit allowance used to fall to one byte and
    every file, however small, went through the step path. A floor of whole small files keeps them in ordinary units."""
    from app.modules.code_graph import partitioned_build
    from app.modules.code_graph.symbol_store import ScratchStore
    files = {f"m/f{k:03d}.py": f"def f{k}(x):\n    return f{(k + 1) % 216}(x)\n" for k in range(216)}
    graph = FakeGraphProvider()
    await project(graph, files)
    oracle = FakeGraphProvider()
    await project(oracle, files)
    want = await whole_build(oracle)
    steps: list = []
    real = partitioned_build.giant_steps
    monkeypatch.setattr(partitioned_build, "giant_steps", lambda *a: steps.append(1) or real(*a))
    calls = iter([0])
    monkeypatch.setattr(partitioned_build, "process_rss", lambda: next(calls, 10**12))   # the base, then far past the ceiling
    budget = BuildBudget(source=_Headroom(512 * MIB), share=0.5, floor_bytes=64 * MIB)
    budget.admit(1)
    budget.unit_fraction, budget.hard_ceiling = 0.12, True
    store = ScratchStore(str(tmp_path), 64 * MIB)
    try:
        await partitioned_build.build_partitioned_edges(
            graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph, batch_files=64,
            partition_files=64, budget=budget, scratch=store)
    finally:
        store.close()
    assert not steps, f"{len(steps)} small files were split into steps"
    assert edge_rows(graph) == want


@pytest.mark.asyncio
async def test_the_final_pass_cannot_remove_an_edge_a_newer_build_wrote(tmp_path) -> None:
    """The delete-side generation fence on the fake store (the real-store tests pin it on each backend): a lapsed owner of generation 4
    runs its final pass after generation 5 wrote its edges, and removes none of them; the same pass of a newer owner removes the stale."""
    from app.modules.code_graph import edge_builder as eb
    from app.modules.code_graph.partitioned_build import _delete_stale

    from .partition_worlds import GENERATORS, edge_rows, project
    graph = FakeGraphProvider()
    await project(graph, GENERATORS["py"](random.Random(31)))
    await build_partitioned_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph,
                                  batch_files=2, partition_files=2, generation=5)
    written = edge_rows(graph)
    assert written and {e["buildGeneration"] for e in graph.code_edges()} == {5}
    index = await eb._index_blocks(graph, ORG_ID, GROUP_ID, await eb._scan_repo_files(graph, ORG_ID, GROUP_ID))

    async def no_fence() -> None:
        return None

    removed = await _delete_stale(graph, ORG_ID, GROUP_ID, index, set(index.blocks_by_record), "a-lapsed-owner", 5, no_fence)
    assert removed == 0 and edge_rows(graph) == written, "a build of generation 4 (deletes below 5) removed a generation-5 edge"
    removed = await _delete_stale(graph, ORG_ID, GROUP_ID, index, set(index.blocks_by_record), "the-next-owner", 6, no_fence)
    assert removed == len(written) and not edge_rows(graph), "a build of generation 6 removes what generation 5 left"
