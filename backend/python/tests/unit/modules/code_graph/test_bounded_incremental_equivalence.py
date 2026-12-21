"""The bounded build's incremental runs leave the graph a full rebuild leaves.

Same worlds as ``test_incremental_equivalence`` (random edits applied as a sync would), but every build, the first full
one and each incremental one, is the bounded build (bindings pre-pass + partitions, selection taken once from the
previous edges), with tiny units, the repo-sized tables in the scratch store behind a 2 KB cache, and a memory budget
small enough that files are split into groups of blocks. The oracle is the legacy whole build over the same files, and
every edge field is compared (key, confidence, resolution, line, context), not only the key and the resolution.
"""
import os
import random

import pytest

from app.modules.code_graph.build_budget import BuildBudget
from app.modules.code_graph.deleted_files import defined_names
from app.modules.code_graph.partitioned_build import build_partitioned_edges
from app.modules.code_graph.symbol_store import ScratchStore
from app.modules.parsers.code_parser import CodeFileParser

from .conftest import GROUP_ID, ORG_ID
from .test_incremental_equivalence import (
    Graph,
    Repo,
    code_edges,
    describe,
    full_graph,
    project,
    rid,
)

SEEDS = range(int(os.environ.get("CODE_GRAPH_EQ_SEEDS", "15")))
STEPS = int(os.environ.get("CODE_GRAPH_EQ_STEPS", "8"))


class _Headroom:
    def available(self) -> int:
        return 12_000          # half of it is the unit: a few KB of facts, so most files are split into groups


def wide_edges(graph: Graph) -> dict[tuple, tuple]:
    return {(e["_from"], e["_to"], e["relationshipType"]): (e.get("confidence"), e.get("resolution"), e.get("line"), e.get("context"))
            for e in graph.code_edges()}


async def bounded(graph: Graph, directory: str, touched=None, deleted_names=frozenset(), unit: int = 2) -> None:
    store = ScratchStore(directory, 2_000)
    try:
        await build_partitioned_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph,
                                      batch_files=unit, partition_files=unit, touched_record_ids=touched,
                                      deleted_names=set(deleted_names), scratch=store,
                                      budget=BuildBudget(source=_Headroom(), share=0.5, floor_bytes=1))
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", SEEDS)
async def test_bounded_incremental_matches_full_build(seed: int, tmp_path) -> None:
    rng = random.Random(seed)
    parser = CodeFileParser()
    repo = Repo(rng)
    graph = Graph()
    for mod in repo.modules:
        await project(graph, parser, repo, mod)
    await bounded(graph, str(tmp_path))
    history: list[str] = []
    for step in range(STEPS):
        changed: set[str] = set()
        deleted: set[str] = set()
        for _ in range(rng.randint(1, 3)):
            more_changed, more_deleted = repo.edit()
            changed |= more_changed
            deleted |= more_deleted
        touched_mods = changed | deleted
        changed = touched_mods & set(repo.modules)
        deleted = touched_mods - set(repo.modules)
        history.append(f"step {step}: changed {sorted(changed)} deleted {sorted(deleted)}")
        deleted_names: set[str] = set()
        for mod in deleted:
            deleted_names |= await defined_names(graph, ORG_ID, rid(mod))
            await graph.delete_blocks_for_records([rid(mod)])
            graph.code_files.pop(rid(mod), None)
            graph.blobs.pop(rid(mod), None)
            graph.referenced_names.pop(rid(mod), None)
        for mod in changed:
            await project(graph, parser, repo, mod)
        touched = {rid(m) for m in changed}
        if touched or deleted:
            await bounded(graph, str(tmp_path), touched, deleted_names)
        expected = await full_graph(parser, repo)
        got, want = code_edges(graph), code_edges(expected)
        assert wide_edges(graph) == wide_edges(expected), f"seed {seed}, {history[-1]}: an edge's confidence, line or context differs"
        assert got == want, (
            f"seed {seed}, {history[-1]}\n" + "\n".join(history[:-1]) + "\n"
            + "missing: " + "; ".join(describe(expected, want - got)) + "\n"
            + "extra: " + "; ".join(describe(graph, got - want)))


@pytest.mark.asyncio
async def test_a_build_without_a_facts_source_is_admitted_like_any_other(tmp_path, monkeypatch) -> None:
    """With no stored facts the node residue feeds the same two builds, admitted on headroom: in process when the repo
    fits, bounded when it does not, and waiting for memory when the host has none."""
    from app.modules.code_graph import bounded_build
    from app.modules.code_graph.build_budget import BuildBudget, WaitingOnMemory

    from .partition_worlds import GENERATORS, project

    graph = Graph()
    await project(graph, GENERATORS["py"](random.Random(7700)))
    ran = []
    real_bounded, real_whole = bounded_build.build_partitioned_edges, bounded_build.eb.build_code_graph_edges

    async def bounded_spy(**kwargs):  # noqa: ANN202
        ran.append("bounded")
        return await real_bounded(**kwargs)

    async def whole_spy(**kwargs):  # noqa: ANN202
        ran.append("in_process")
        return await real_whole(**kwargs)

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded_spy)
    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", whole_spy)

    class Plenty:
        def available(self):  # noqa: ANN202
            return 8 << 30

    async def build(budget):  # noqa: ANN202
        return await bounded_build.build_repo_edges(
            graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None, deleted_names=set(),
            facts_source=None, budget=budget, directory=str(tmp_path))

    await build(BuildBudget(source=Plenty()))
    assert ran == ["in_process"] and graph.code_edges()
    in_process_edges = {(e["_from"], e["_to"], e["relationshipType"]) for e in graph.code_edges()}
    graph.edges.clear()
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 40)        # the estimate says: far over the reservation
    await build(BuildBudget(source=Plenty()))
    assert ran == ["in_process", "bounded"]
    assert {(e["_from"], e["_to"], e["relationshipType"]) for e in graph.code_edges()} == in_process_edges

    class Starved:
        def available(self):  # noqa: ANN202
            return 1 << 20

    with pytest.raises(WaitingOnMemory):                # and it waits for memory like any other build
        await build(BuildBudget(source=Starved()))


_DELETION_WORLD = {
    "far/other.py": "def helper():\n    return 2\n",
    "pkg/caller.py": "def run():\n    return helper()\n",
    "pkg/zz_near.py": "def helper():\n    return 1\n",
}


@pytest.mark.asyncio
async def test_the_callers_of_a_deleted_file_lose_their_edges_in_the_bounded_incremental_build(tmp_path) -> None:
    """A file deleted with nothing else touched: only the names it defined (``deleted_names``) say which files referenced them, so those
    files are re-resolved, and a call that bound to the deleted definition binds to the other one. Left out of the changed names, the
    caller is not re-resolved and keeps no edge (a mutant the random worlds kill only at their larger sizes)."""
    from app.modules.code_graph.edge_builder import build_code_graph_edges

    from .conftest import FakeGraphProvider
    from .partition_worlds import edge_rows
    from .partition_worlds import project as project_files

    graph = FakeGraphProvider()
    await project_files(graph, _DELETION_WORLD)
    store = ScratchStore(str(tmp_path), 2_000)
    try:
        async def run(touched, deleted_names) -> None:
            await build_partitioned_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph, batch_files=1,
                                          partition_files=1, touched_record_ids=touched, deleted_names=set(deleted_names), scratch=store,
                                          budget=BuildBudget(source=_Headroom(), share=0.5, floor_bytes=1))
        await run(None, ())
        assert any(k[2] == "CALLS" for k in edge_rows(graph)), "the caller must have an edge to lose"
        lib = next(r for r, path in graph.code_files.items() if path == "pkg/zz_near.py")
        names = await defined_names(graph, ORG_ID, lib)
        assert "helper" in names
        await graph.delete_blocks_for_records([lib])
        for table in (graph.code_files, graph.blobs, graph.referenced_names):
            table.pop(lib, None)
        await run(set(), names)
    finally:
        store.close()
    expected = FakeGraphProvider()
    await project_files(expected, {k: v for k, v in _DELETION_WORLD.items() if k != "pkg/zz_near.py"})
    await build_code_graph_edges(graph_provider=expected, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=expected)
    assert any(k[2] == "CALLS" for k in edge_rows(expected)), "the call binds to the definition that is left"
    assert edge_rows(graph) == edge_rows(expected)
