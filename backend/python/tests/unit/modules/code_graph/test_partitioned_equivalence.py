"""TC-3 (G-43): a path-ordered partitioned build leaves the edges a whole build leaves, in every family.

Compares every edge field the gate names (key, confidence, resolution, line, context), from an empty graph and from a
graph holding a different state of the same repo (a crash-retry). Seeds: ``CODE_GRAPH_PARTITION_SEEDS`` (default 3 per
family at T0; the nightly job passes a fresh base seed in ``CODE_GRAPH_PARTITION_SEED0`` and prints it).
"""
import os

import pytest

from .partition_worlds import GENERATORS, one

SEED0 = int(os.environ.get("CODE_GRAPH_PARTITION_SEED0", "7700"))
SEEDS = range(SEED0, SEED0 + int(os.environ.get("CODE_GRAPH_PARTITION_SEEDS", "3")))


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True], ids=["empty-graph", "stale-graph"])
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("family", sorted(set(GENERATORS) - {"govote"}))   # the reference loop does not pin the Go vote
async def test_partitions_write_the_edges_a_whole_build_writes(family: str, seed: int, stale: bool) -> None:
    problems = await one(family, seed, [1, 2, 7], stale=stale)
    assert not problems, f"seed {seed}\n" + "\n".join(problems)


@pytest.mark.asyncio
@pytest.mark.parametrize("family", ["py"])
async def test_the_binding_chain_needs_the_fixed_point_loop(family: str) -> None:
    """Negative control that bites: without the bindings loop the Python chain world loses edges (review r1: 2/2 seeds)."""
    bad = [p for seed in range(7700, 7703) for p in await one(family, seed, [1], control="no-loop")]
    assert bad, "removing the fixed-point loop changed nothing: the oracle cannot see a missing binding pass"


@pytest.mark.asyncio
@pytest.mark.parametrize("sizes", [(1, 1), (2, 7), (7, 1), (3, 2)], ids=lambda s: f"B{s[0]}K{s[1]}")
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("family", sorted(GENERATORS))
async def test_the_prepass_build_writes_the_edges_a_whole_build_writes(family: str, seed: int, sizes: tuple) -> None:
    """The product's pre-pass + partitions (no fixed-point loop, no partner pull-in) against the whole build."""
    from .partition_worlds import prepass_problems
    problems = await prepass_problems(family, seed, *sizes)
    assert not problems, "\n".join(problems)


@pytest.mark.asyncio
async def test_a_per_unit_go_vote_writes_a_wrong_edge(monkeypatch) -> None:
    """Negative control (R2-1): with the repo-wide vote not pinned, 1-file units vote alone and the oracle sees it."""
    from app.modules.code_graph.import_resolution import ImportResolution
    from .partition_worlds import prepass_problems
    monkeypatch.setattr(ImportResolution, "pin_go_modules", lambda self, modules: None)
    assert [p for seed in range(7700, 7704) for p in await prepass_problems("govote", seed, 1, 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("sizes", [(1, 1), (3, 2)], ids=lambda s: f"B{s[0]}K{s[1]}")
@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("family", sorted(GENERATORS))
async def test_the_spilled_prepass_build_writes_the_same_edges(family: str, seed: int, sizes: tuple, tmp_path) -> None:
    """Every repo-sized table in the scratch store behind a 2 KB cache: still the whole build's edges."""
    from .partition_worlds import prepass_problems
    problems = await prepass_problems(family, seed, *sizes, spill_dir=str(tmp_path))
    assert not problems, "\n".join(problems)


@pytest.mark.asyncio
async def test_a_budgeted_build_shrinks_its_units_when_a_cotenant_takes_memory(tmp_path) -> None:
    """The units follow the headroom of the moment (scripted), and the edges are still the whole build's."""
    import random

    from app.modules.code_graph.build_budget import BuildBudget
    from app.modules.code_graph.partitioned_build import build_partitioned_edges
    from .conftest import FakeGraphProvider
    from .partition_worlds import GROUP_ID, ORG_ID, edge_rows, project, whole_build

    files = GENERATORS["py"](random.Random(7700))
    want_graph = FakeGraphProvider()
    await project(want_graph, files)
    want = await whole_build(want_graph)
    graph = FakeGraphProvider()
    await project(graph, files)

    units: list[int] = []

    class Source:
        def available(self):
            return (4096 << 20) if len(units) < 2 else (130 << 20)    # a co-tenant takes the memory after two units

    async def nosleep(_):
        return None

    budget = BuildBudget(source=Source(), sleep=nosleep, floor_bytes=32 << 20)
    budget.admit(1 << 40)
    real = budget.unit_bytes

    async def spy() -> int:
        allowed = await real()
        units.append(allowed)
        return allowed

    budget.unit_bytes = spy
    await build_partitioned_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph,
                                  batch_files=1, partition_files=1, budget=budget)
    assert edge_rows(graph) == want
    assert len(units) >= 3 and units[-1] < units[0], units   # the unit allowance shrank once the co-tenant took memory


@pytest.mark.asyncio
async def test_a_selection_past_the_measured_crossover_is_built_in_full(tmp_path) -> None:
    import random
    from app.modules.code_graph.build_cost import BuildCosts
    from app.modules.code_graph.partitioned_build import build_partitioned_edges
    from .conftest import FakeGraphProvider
    from .partition_worlds import GROUP_ID, ORG_ID, edge_rows, project, whole_build

    files = GENERATORS["py"](random.Random(7701))
    want_graph = FakeGraphProvider()
    await project(want_graph, files)
    want = await whole_build(want_graph)
    graph = FakeGraphProvider()
    await project(graph, files)
    persisted = []

    async def persist(ids):
        persisted.append(ids)

    touched = set(list(graph.code_files)[:3])
    costs = BuildCosts(full_ms=1000, incremental_ms=1000, incremental_records=100)     # crossover: 100 records... 
    result = await build_partitioned_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph, batch_files=2,
        partition_files=2, touched_record_ids=touched, persist_selection=persist,
        costs=BuildCosts(full_ms=10, incremental_ms=1000, incremental_records=100))   # crossover 1 record: 3 touched > 1
    assert persisted == [["*"]], "past the crossover the build is full and says so"
    assert edge_rows(graph) == want


@pytest.mark.asyncio
async def test_a_file_whose_facts_exceed_a_unit_is_skipped_and_keeps_its_edges() -> None:
    import random
    from app.modules.code_graph.build_budget import BuildBudget
    from app.modules.code_graph.partitioned_build import build_partitioned_edges
    from .conftest import FakeGraphProvider
    from .partition_worlds import GROUP_ID, ORG_ID, edge_rows, project, whole_build

    graph = FakeGraphProvider()
    await project(graph, GENERATORS["py"](random.Random(7700)))
    await whole_build(graph)
    before = edge_rows(graph)

    class Tiny:
        def available(self):
            return 6000          # bytes: only the smallest files' facts fit one unit

    async def nosleep(_):
        return None

    budget = BuildBudget(source=Tiny(), share=1.0, floor_bytes=1, sleep=nosleep)
    budget.admit(1 << 30)
    result = await build_partitioned_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                           facts_source=graph, batch_files=1, partition_files=1, budget=budget)
    assert result.skipped_files, "no file was big enough to skip: the world or the limit is wrong"
    affected = set(result.skipped_files)              # the skipped files and the files that read them
    assert set(result.partial_readers) <= affected
    blocks = {f"blocks/{k}" for k, b in graph.blocks.items() if b["recordId"] in affected}
    kept = {k for k in before if k[0] in blocks}
    assert kept and kept <= set(edge_rows(graph)), "a skipped file, or a file reading it, lost the edges it had"


@pytest.mark.asyncio
async def test_files_that_read_a_skipped_file_through_any_binding_kind_are_found() -> None:
    import random
    from app.modules.code_graph import edge_builder as eb
    from app.modules.code_graph.partitioned_build import MemoryBindingStore, readers_of
    from .conftest import FakeGraphProvider
    from .partition_worlds import GROUP_ID, ORG_ID, project

    graph = FakeGraphProvider()
    await project(graph, GENERATORS["py"](random.Random(7700)))
    files = await eb._scan_repo_files(graph, ORG_ID, GROUP_ID)
    index = await eb._index_blocks(graph, ORG_ID, GROUP_ID, files)
    by_path = {path: record for record, path in index.file_by_record.items()}
    skipped_path = next(iter(sorted(by_path)))
    skipped_record = by_path[skipped_path]
    a, b, c, d, e = sorted(set(by_path) - {skipped_path})[:5]
    block = index.blocks_by_record[skipped_record][0]
    store = MemoryBindingStore()
    store.put(a, {"module_imports": {skipped_path}})
    store.put(b, {"symbol_bindings": {"name": block}})
    store.put(c, {"module_bindings": {"m": skipped_path}})
    store.put(d, {"value_imports": {"v": (skipped_path, "x")}})
    store.put(e, {"module_imports": {"some/other.py"}})
    found = readers_of(store, index, {skipped_record})
    assert found == {by_path[a], by_path[b], by_path[c], by_path[d]}
