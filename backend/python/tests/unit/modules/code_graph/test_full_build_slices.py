"""A full build resolves its files' calls a slice at a time and writes what resolving them all at once writes (SC-1).

Each file's call facts are read from its blob, resolved, written and dropped with its slice; the imports,
heritage and type tables every file's resolution reads are loaded for all files first. A slice of one file
is the hardest case: every call resolves while no other file's calls are held.
"""
import random

import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.code_graph import edge_builder
from app.modules.code_graph.deleted_files import defined_names
from app.modules.code_graph.edge_builder import EdgeBuildResult, build_code_graph_edges
from app.modules.parsers.code_parser import CodeFileParser

from .conftest import GROUP_ID, ORG_ID
from .test_incremental_equivalence import (
    C_BASE,
    C_EDITS,
    Graph,
    Repo,
    c_rid,
    code_edges,
    full_c_graph,
    project,
    project_c,
)

_CALLS = {RecordRelations.CALLS.value, RecordRelations.INDIRECT_CALL.value}
_WHOLE = 10_000


def _written(graph: Graph) -> set[tuple]:
    return {(e["_from"], e["_to"], e["relationshipType"], e.get("resolution"), e.get("confidence"),
             e.get("context"), e.get("line")) for e in graph.code_edges()}


def _counts(result: EdgeBuildResult) -> dict:
    fields = result.as_log_fields()
    fields.pop("duration_s")
    return fields


async def _python_repo(seed: int) -> Graph:
    graph, parser, repo = Graph(), CodeFileParser(), Repo(random.Random(seed))
    for mod in repo.modules:
        await project(graph, parser, repo, mod)
    return graph


async def _c_repo() -> Graph:
    graph, parser = Graph(), CodeFileParser()
    for path, text in C_BASE.items():
        await project_c(graph, parser, path, text)
    return graph


async def _build(graph: Graph, slice_files: int, monkeypatch: pytest.MonkeyPatch, **kwargs) -> EdgeBuildResult:
    monkeypatch.setattr(edge_builder, "FULL_BUILD_CHUNK_FILES", slice_files)
    return await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                        facts_source=graph, **kwargs)


@pytest.mark.parametrize("seed", range(12))
async def test_a_python_repo_built_a_file_at_a_time_gets_the_edges_of_one_pass(seed, monkeypatch) -> None:
    sliced, whole = await _python_repo(seed), await _python_repo(seed)
    sliced_result = await _build(sliced, 1, monkeypatch)
    whole_result = await _build(whole, _WHOLE, monkeypatch)
    assert _written(sliced) == _written(whole)
    assert _counts(sliced_result) == _counts(whole_result)


async def test_a_c_repo_built_a_file_at_a_time_gets_the_edges_of_one_pass(monkeypatch) -> None:
    """Includes, macros and the include scope of one file are read while another file's calls resolve."""
    sliced, whole = await _c_repo(), await _c_repo()
    sliced_result = await _build(sliced, 1, monkeypatch)
    whole_result = await _build(whole, _WHOLE, monkeypatch)
    assert _written(sliced) == _written(whole)
    assert _counts(sliced_result) == _counts(whole_result)
    assert sliced_result.edges_by_type.get(RecordRelations.CALLS.value)


async def test_only_one_slice_holds_its_calls_while_it_resolves(monkeypatch) -> None:
    graph = await _c_repo()
    resolve_calls = edge_builder._resolve_calls
    slices: list[set[str]] = []

    def checked(builder, index, records) -> None:
        held = {row.record_id for row in index.rows.values()
                if any(fact.get("relation") in _CALLS for fact in row.pending_edges)}
        assert held <= records
        slices.append(set(records))
        resolve_calls(builder, index, records)

    monkeypatch.setattr(edge_builder, "_resolve_calls", checked)
    await _build(graph, 2, monkeypatch)
    assert len(slices) > 1
    assert set().union(*slices) == set(graph.blobs)


async def test_a_dry_run_in_slices_writes_nothing_and_counts_every_slice(monkeypatch) -> None:
    graph = await _c_repo()
    dry = await _build(graph, 1, monkeypatch, dry_run=True)
    assert graph.code_edges() == []
    real = await _build(graph, 1, monkeypatch)
    assert dry.edges_written == real.edges_written == len(graph.code_edges())


# Two impls in two files put the same IMPLEMENTS edge on the type in a third: one pass writes it once.
_RUST_IMPLS = {
    "core/src/lib.rs": b"pub mod runner;\npub mod engine;\npub mod small;\npub mod wide;\n",
    "core/src/runner.rs": b"pub trait Runner<T> { fn run(&self, value: T); }\n",
    "core/src/engine.rs": b"pub struct Engine {}\n",
    "core/src/small.rs": b"use crate::runner::Runner;\nuse crate::engine::Engine;\n"
                         b"impl Runner<u8> for Engine { fn run(&self, value: u8) {} }\n",
    "core/src/wide.rs": b"use crate::runner::Runner;\nuse crate::engine::Engine;\n\n\n"
                        b"impl Runner<u16> for Engine { fn run(&self, value: u16) {} }\n",
}


async def test_an_edge_two_slices_find_on_a_third_file_s_block_is_written_once(graph, index_file, monkeypatch) -> None:
    for i, (path, src) in enumerate(_RUST_IMPLS.items()):
        await index_file(f"r{i}", path, src, "rust")
    sliced_result = await _build(graph, 1, monkeypatch)
    sliced = _written(graph)
    whole_result = await _build(graph, _WHOLE, monkeypatch)
    assert whole_result.edges_by_type.get(RecordRelations.IMPLEMENTS.value) == 1
    assert _counts(sliced_result) == _counts(whole_result)
    assert sliced == _written(graph)


@pytest.mark.parametrize("case", sorted(C_EDITS))
async def test_an_incremental_build_past_a_slice_is_built_whole_in_slices(case, monkeypatch) -> None:
    """A header edit in a kernel-size repo re-resolves most of it: held at once, its calls ran out of memory."""
    parser = CodeFileParser()
    graph = await full_c_graph(parser, C_BASE)
    edited = {path: text for path, text in C_EDITS[case].items() if text is not None}
    deleted_names: set[str] = set()
    for path in C_EDITS[case].keys() - edited.keys():
        deleted_names |= await defined_names(graph, ORG_ID, c_rid(path))
        await graph.delete_blocks_for_records([c_rid(path)])
        graph.code_files.pop(c_rid(path))
        graph.blobs.pop(c_rid(path))
    for path, text in edited.items():
        await project_c(graph, parser, path, text)

    resolve = edge_builder._resolve

    def one_slice_at_most(builder, index, records):
        assert len(records) <= 1, "an incremental build past a slice resolved its files' calls at once"
        return resolve(builder, index, records)

    monkeypatch.setattr(edge_builder, "_resolve", one_slice_at_most)
    result = await _build(graph, 1, monkeypatch, touched_record_ids={c_rid(p) for p in edited},
                          deleted_names=deleted_names)
    assert result.files_reresolved in (1, len(graph.blobs))
    after = {path: text for path, text in {**C_BASE, **C_EDITS[case]}.items() if text is not None}
    monkeypatch.undo()
    assert code_edges(graph) == code_edges(await full_c_graph(parser, after))
