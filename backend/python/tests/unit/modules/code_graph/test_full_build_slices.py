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

    resolve, resolve_calls = edge_builder._resolve, edge_builder._resolve_calls
    sliced: list[set[str]] = []

    def one_slice_at_most(builder, index, records) -> list[tuple]:
        assert len(records) <= 1, "an incremental build past a slice resolved its files' calls at once"
        return resolve(builder, index, records)

    def one_slice_held(builder, index, records) -> None:
        held = {row.record_id for row in index.rows.values()
                if any(fact.get("relation") in _CALLS for fact in row.pending_edges)}
        assert held <= records
        sliced.append(set(records))
        resolve_calls(builder, index, records)

    with monkeypatch.context() as patched:
        patched.setattr(edge_builder, "_resolve", one_slice_at_most)
        patched.setattr(edge_builder, "_resolve_calls", one_slice_held)
        result = await _build(graph, 1, patched, touched_record_ids={c_rid(p) for p in edited},
                              deleted_names=deleted_names)
    if result.full:
        assert result.files_reresolved == len(graph.blobs)
        assert set().union(*sliced) == set(graph.blobs) and all(len(part) == 1 for part in sliced)
    else:
        assert result.files_reresolved == 1 and not sliced
    after = {path: text for path, text in {**C_BASE, **C_EDITS[case]}.items() if text is not None}
    assert code_edges(graph) == code_edges(await full_c_graph(parser, after))



class _LeaseLost(Exception):
    pass


async def test_a_lost_lease_stops_a_sliced_build_before_it_deletes_anything(monkeypatch) -> None:
    graph = await _c_repo()
    await _build(graph, 1, monkeypatch)
    before = _written(graph)
    fences = 0

    async def lost_after_two() -> None:
        nonlocal fences
        fences += 1
        if fences > 2:
            raise _LeaseLost

    with pytest.raises(_LeaseLost):
        await _build(graph, 1, monkeypatch, fence=lost_after_two)
    assert _written(graph) >= before


# make() returns a Svc by b.py's type table; another class has a ping too, so without it the call cannot resolve.
_READS_A_TYPE_TABLE = {
    "pkg/b.py": b"class Svc:\n    def ping(self):\n        return 1\n\n\ndef make() -> Svc:\n    return Svc()\n",
    "pkg/c.py": b"class Other:\n    def ping(self):\n        return 2\n",
    "pkg/a.py": b"from pkg.b import make\n\n\ndef run():\n    return make().ping()\n",
    "pkg/d.py": b"def spare():\n    return 3\n",
}


async def test_a_file_reading_an_unreadable_file_keeps_its_edges(graph, index_file, monkeypatch) -> None:
    for i, (path, src) in enumerate(_READS_A_TYPE_TABLE.items()):
        await index_file(f"r{i}", path, src, "python")
    await _build(graph, 1, monkeypatch)
    ping = {e["_to"] for e in graph.code_edges(RecordRelations.CALLS.value)}
    named = {graph.blocks[to.partition("/")[2]].get("qualifiedName") for to in ping}
    assert "method:Svc.ping" in named, named
    del graph.blobs["r0"]
    result = await _build(graph, 1, monkeypatch)
    assert result.facts_missing == 1
    assert {e["_to"] for e in graph.code_edges(RecordRelations.CALLS.value)} >= ping


async def test_an_edge_from_a_file_is_not_held_as_written_from_elsewhere(graph, index_file, monkeypatch) -> None:
    """A TypeScript export starts at its file, not a block: in its own slice, it is not another file's."""
    files = {"web/a.ts": b"export function a() { return 1; }\n",
             "web/index.ts": b"export { a } from './a';\nexport * from './b';\n",
             "web/b.ts": b"export const b = 2;\n"}
    for i, (path, src) in enumerate(files.items()):
        await index_file(f"r{i}", path, src, "typescript")
    builders = []
    resolve_calls = edge_builder._resolve_calls

    def kept(builder, index, records) -> None:
        builders.append(builder)
        resolve_calls(builder, index, records)

    monkeypatch.setattr(edge_builder, "_resolve_calls", kept)
    await _build(graph, 1, monkeypatch)
    assert graph.code_edges()
    assert builders and not builders[0].written_from_elsewhere


async def test_a_file_emptied_in_a_change_past_a_slice_loses_its_own_edges(graph, index_file, monkeypatch) -> None:
    files = {"pkg/y.py": b"def g():\n    return 1\n",
             "pkg/x.py": b"def f():\n    from pkg.y import g\n    return g()\n",
             "pkg/z.py": b"from pkg.x import f\n\n\ndef h():\n    return f()\n",
             "pkg/w.py": b"from pkg.x import f\n\n\ndef k():\n    return f()\n"}
    for i, (path, src) in enumerate(files.items()):
        await index_file(f"r{i}", path, src, "python")
    await _build(graph, 1, monkeypatch)
    from_x = [e for e in graph.code_edges() if e["_from"].endswith("/r1") or
              graph.blocks.get(e["_from"].partition("/")[2], {}).get("recordId") == "r1"]
    assert from_x
    deleted = await defined_names(graph, ORG_ID, "r1")
    # Its blocks go and the file stays, with the edges it starts itself (its imports).
    doomed = {key for key, block in graph.blocks.items() if block.get("recordId") == "r1"}
    graph.edges = [e for e in graph.edges if e["_from"].partition("/")[2] not in doomed
                   and e["_to"].partition("/")[2] not in doomed]
    for key in doomed:
        graph.blocks.pop(key)
    result = await _build(graph, 1, monkeypatch, touched_record_ids={"r1"}, deleted_names=deleted)
    assert result.full
    assert not [e for e in graph.code_edges() if e["_from"].endswith("/r1")]


# T's base is bound by t.py's imports (two classes are named Base): with t.py unreadable, every caller that reaches ping through T's bases
# read them, the one that found its base list cached as much as the one that worked it out.
_BASES_FROM_AN_UNREADABLE_FILE = {
    "pkg/base.py": b"class Base:\n    def ping(self):\n        return 1\n",
    "pkg/elsewhere.py": b"class Base:\n    def ping(self):\n        return 3\n",
    "pkg/other.py": b"class Other:\n    def ping(self):\n        return 2\n",
    "pkg/t.py": b"from pkg.base import Base\n\n\nclass T(Base):\n    pass\n",
    "pkg/a1.py": b"from pkg.t import T\n\n\ndef first(t: T):\n    return t.ping()\n",
    "pkg/a2.py": b"from pkg.t import T\n\n\ndef second(t: T):\n    return t.ping()\n",
}


async def test_every_caller_of_a_cached_base_list_keeps_its_edges(graph, index_file, monkeypatch) -> None:
    for i, (path, src) in enumerate(_BASES_FROM_AN_UNREADABLE_FILE.items()):
        await index_file(f"r{i}", path, src, "python")
    await _build(graph, 1, monkeypatch)
    before = {(e["_from"], e["_to"]) for e in graph.code_edges(RecordRelations.CALLS.value)}
    callers = {graph.blocks[f.partition("/")[2]].get("recordId") for f, _ in before}
    assert {"r4", "r5"} <= callers, callers
    del graph.blobs["r3"]
    result = await _build(graph, 1, monkeypatch)
    assert result.facts_missing == 1
    assert {(e["_from"], e["_to"]) for e in graph.code_edges(RecordRelations.CALLS.value)} >= before


async def test_the_blocks_whose_external_refs_a_sliced_build_wrote_are_counted_across_its_slices(graph, index_file, monkeypatch) -> None:
    """The count adds over the slices (each flush writes its own files' lists): the python repos above call no library, so their
    equal counts could not show a slice's count replacing the last one's."""
    for i in range(3):
        await index_file(f"ext{i}", f"src/m{i}.py", f"import requests\n\n\ndef f{i}(url):\n    return requests.get(url)\n".encode(), "python")
    sliced = await _build(graph, 1, monkeypatch)
    assert sliced.external_refs_written == 3
    assert (await _build(graph, 1, monkeypatch)).external_refs_written == 0      # the lists are stored: nothing to write again


async def test_an_incremental_build_turned_into_a_sliced_full_build_persists_a_full_selection(monkeypatch) -> None:
    """A retry of a build that died in its slices must read the selection of a full build ("*"), as the cost-crossover conversion
    writes, not the incremental one it started from: a retry that outgrew its memory would otherwise be built bounded, incrementally."""
    graph = await _python_repo(3)
    persisted: list[list[str]] = []

    async def persist(selection: list[str]) -> None:
        persisted.append(list(selection))

    touched = {next(iter(graph.code_files))}
    result = await _build(graph, 1, monkeypatch, touched_record_ids=touched, persist_selection=persist)
    assert result.full and result.files_reresolved > 1
    assert persisted[-1][0] == "*", persisted
