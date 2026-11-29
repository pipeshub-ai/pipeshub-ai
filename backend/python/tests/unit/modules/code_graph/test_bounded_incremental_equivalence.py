"""The bounded build's incremental runs leave the graph a full rebuild leaves (G-43 TC-8).

Same worlds as ``test_incremental_equivalence`` (random edits applied as a sync would), but every build, the first full
one and each incremental one, is the bounded build (bindings pre-pass + partitions, selection taken once from the
previous edges), with tiny units. The oracle is the legacy whole build over the same files.
"""
import os
import random

import pytest

from app.modules.code_graph.deleted_files import defined_names
from app.modules.code_graph.partitioned_build import build_partitioned_edges
from app.modules.parsers.code_parser import CodeFileParser

from .conftest import GROUP_ID, ORG_ID
from .test_incremental_equivalence import Graph, Repo, code_edges, describe, full_graph, project, rid

SEEDS = range(int(os.environ.get("CODE_GRAPH_EQ_SEEDS", "15")))
STEPS = int(os.environ.get("CODE_GRAPH_EQ_STEPS", "8"))


async def bounded(graph: Graph, touched=None, deleted_names=frozenset(), unit: int = 2) -> None:
    await build_partitioned_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph,
                                  batch_files=unit, partition_files=unit, touched_record_ids=touched,
                                  deleted_names=set(deleted_names))


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", SEEDS)
async def test_bounded_incremental_matches_full_build(seed: int) -> None:
    rng = random.Random(seed)
    parser = CodeFileParser()
    repo = Repo(rng)
    graph = Graph()
    for mod in repo.modules:
        await project(graph, parser, repo, mod)
    await bounded(graph)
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
            await bounded(graph, touched, deleted_names)
        expected = await full_graph(parser, repo)
        got, want = code_edges(graph), code_edges(expected)
        assert got == want, (
            f"seed {seed}, {history[-1]}\n" + "\n".join(history[:-1]) + "\n"
            + "missing: " + "; ".join(describe(expected, want - got)) + "\n"
            + "extra: " + "; ".join(describe(graph, got - want)))
