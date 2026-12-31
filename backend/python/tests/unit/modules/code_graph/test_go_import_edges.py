"""Go imports are IMPORTS_FROM edges to each non-test file of the imported package, and an incremental build that adds
a file to a package gives the package's importers (exactly those) their edge to it."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.code_graph import deleted_files
from app.modules.code_graph.edge_builder import EdgeBuildResult, build_code_graph_edges

from .conftest import GROUP_ID, ORG_ID
from .test_import_binding import _targets

IMPORTS_FROM = RecordRelations.IMPORTS_FROM.value


async def _full(graph) -> EdgeBuildResult:
    return await build_code_graph_edges(graph_provider=graph, facts_source=graph, org_id=ORG_ID, record_group_id=GROUP_ID)


async def _incremental(graph, touched, deleted=frozenset()) -> EdgeBuildResult:
    return await build_code_graph_edges(graph_provider=graph, facts_source=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                        touched_record_ids=set(touched), deleted_names=set(deleted))


def _edges(graph) -> set[tuple[str, str, str]]:
    return {(e["_from"], e["_to"], e["relationshipType"]) for e in graph.code_edges()}


async def _world(graph, index_file, files) -> None:
    graph.code_files["gomod"] = "go.mod"
    for record_id, (path, src) in files.items():
        await index_file(record_id, path, src, "go")
    await _full(graph)


async def _same_as_full(graph) -> None:
    incremental = _edges(graph)
    await _full(graph)
    assert incremental == _edges(graph)


STORE = {
    "s": ("store/store.go", b"package store\n\ntype Store struct{}\n\nfunc New() *Store { return &Store{} }\n"),
    "k": ("store/keys.go", b"package store\n\nfunc Key(s string) string { return s }\n"),
    "t": ("store/store_test.go", b"package store\n\nimport \"testing\"\n\nfunc TestNew(t *testing.T) { New() }\n"),
    "m": ("cmd/app/main.go", b"package main\n\nimport (\n\t\"fmt\"\n\t\"example.com/app/store\"\n)\n\n"
                             b"func main() { fmt.Println(store.New()) }\n"),
    "x": ("cmd/app/main_test.go", b"package main\n\nimport \"example.com/app/store\"\n\nfunc TestX() { store.Key(\"\") }\n"),
}


@pytest.mark.asyncio
async def test_an_import_is_an_edge_to_each_non_test_file_of_the_package(graph, index_file) -> None:
    await _world(graph, index_file, STORE)
    # A test file is never a target; it imports like any file; `fmt` is outside the repo.
    assert _targets(graph, IMPORTS_FROM, "cmd/app/main.go") == {"store/store.go", "store/keys.go"}
    assert _targets(graph, IMPORTS_FROM, "cmd/app/main_test.go") == {"store/store.go", "store/keys.go"}


TWO_V1 = {
    "a1": ("a/v1/a.go", b"package v1\n\nfunc A() {}\n"),
    "b1": ("b/v1/b.go", b"package v1\n\nfunc B() {}\n"),
    "ia": ("cmd/ia/main.go", b"package main\n\nimport v1 \"example.com/app/a/v1\"\n\nfunc main() { v1.A() }\n"),
    "ib": ("cmd/ib/main.go", b"package main\n\nimport v1 \"example.com/app/b/v1\"\n\nfunc main() { v1.B() }\n"),
    "ix": ("cmd/ix/main.go", b"package main\n\nimport v1 \"k8s.io/api/core/v1\"\n\nfunc main() { _ = v1.Pod{} }\n"),
}


@pytest.mark.asyncio
async def test_a_file_added_to_a_package_selects_exactly_its_importers(graph, index_file) -> None:
    """Not the importers of another `v1` folder or of an external `.../v1` (review F6)."""
    await _world(graph, index_file, TWO_V1)
    await index_file("a2", "a/v1/extra.go", b"package v1\n\nfunc Extra() {}\n", "go")
    result = await _incremental(graph, {"a2"})
    assert "a/v1/extra.go" in _targets(graph, IMPORTS_FROM, "cmd/ia/main.go")
    assert result.files_reresolved == 2  # a2 and ia
    await _same_as_full(graph)


@pytest.mark.asyncio
async def test_a_body_edit_selects_no_more_than_the_importers(graph, index_file) -> None:
    await _world(graph, index_file, TWO_V1)
    await index_file("a1", "a/v1/a.go", b"package v1\n\nfunc A() { _ = 1 }\n", "go")
    result = await _incremental(graph, {"a1"})
    assert result.files_reresolved == 2  # a1 and ia, which points into it already
    await _same_as_full(graph)


@pytest.mark.asyncio
async def test_a_test_file_added_to_a_package_selects_no_importer(graph, index_file) -> None:
    await _world(graph, index_file, TWO_V1)
    await index_file("at", "a/v1/a_test.go", b"package v1\n\nfunc TestA() { A() }\n", "go")
    result = await _incremental(graph, {"at"})
    assert result.files_reresolved == 1
    await _same_as_full(graph)


@pytest.mark.asyncio
async def test_a_file_added_to_the_module_root_package_reaches_its_importer(graph, index_file) -> None:
    await _world(graph, index_file, {
        "r": ("app.go", b"package app\n\nfunc Root() {}\n"),
        "c": ("cmd/c/main.go", b"package main\n\nimport \"example.com/app\"\n\nfunc main() { app.Root() }\n"),
        "s": ("store/s.go", b"package store\n\nfunc S() {}\n"),
        "d": ("cmd/d/main.go", b"package main\n\nimport \"example.com/app/store\"\n\nfunc main() { store.S() }\n")})
    await index_file("r2", "extra.go", b"package app\n\nfunc Extra() {}\n", "go")
    await _incremental(graph, {"r2"})
    assert _targets(graph, IMPORTS_FROM, "cmd/c/main.go") == {"app.go", "extra.go"}
    await _same_as_full(graph)


@pytest.mark.asyncio
async def test_a_removed_package_file_loses_its_edge(graph, index_file) -> None:
    await _world(graph, index_file, {**TWO_V1, "a2": ("a/v1/extra.go", b"package v1\n\nfunc Extra() {}\n")})
    assert "a/v1/extra.go" in _targets(graph, IMPORTS_FROM, "cmd/ia/main.go")
    names = await deleted_files.defined_names(graph, ORG_ID, "a2")
    await graph.delete_blocks_for_records(["a2"])
    graph.code_files.pop("a2")
    graph.blobs.pop("a2")
    await _incremental(graph, set(), names)
    assert _targets(graph, IMPORTS_FROM, "cmd/ia/main.go") == {"a/v1/a.go"}
    await _same_as_full(graph)


class _Headroom:
    def available(self) -> int:
        return 12_000


@pytest.mark.asyncio
async def test_the_partitioned_build_selects_the_new_files_importers_too(graph, index_file, tmp_path) -> None:
    """The bounded (partitioned) build takes its own selection: it must gain the same edge as the in-process one."""
    from app.modules.code_graph.build_budget import BuildBudget
    from app.modules.code_graph.partitioned_build import build_partitioned_edges
    from app.modules.code_graph.symbol_store import ScratchStore

    await _world(graph, index_file, TWO_V1)
    await index_file("a2", "a/v1/extra.go", b"package v1\n\nfunc Extra() {}\n", "go")
    store = ScratchStore(str(tmp_path), 2_000)
    try:
        await build_partitioned_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph,
                                      batch_files=2, partition_files=2, touched_record_ids={"a2"}, deleted_names=set(),
                                      scratch=store, budget=BuildBudget(source=_Headroom(), share=0.5, floor_bytes=1))
    finally:
        store.close()
    assert "a/v1/extra.go" in _targets(graph, IMPORTS_FROM, "cmd/ia/main.go")
    await _same_as_full(graph)


@pytest.mark.asyncio
async def test_a_file_added_under_a_nested_module_reaches_its_importers(graph, index_file) -> None:
    """`sub/go.mod` is its own module: a file added to `sub/x` owes `example.com/sub/x`'s importers an edge."""
    graph.code_files["gomod2"] = "sub/go.mod"
    await _world(graph, index_file, {
        "a": ("lib/a.go", b"package lib\n\nfunc A() {}\n"),
        "s": ("sub/x/s.go", b"package x\n\nfunc S() {}\n"),
        "m": ("cmd/m/main.go", b"package main\n\nimport (\n\t\"example.com/app/lib\"\n\t\"example.com/sub/x\"\n)\n\n"
                               b"func main() { lib.A(); x.S() }\n"),
        "n": ("sub/cmd/main.go", b"package main\n\nimport \"example.com/sub/x\"\n\nfunc main() { x.S() }\n")})
    assert _targets(graph, IMPORTS_FROM, "sub/cmd/main.go") == {"sub/x/s.go"}
    await index_file("s2", "sub/x/extra.go", b"package x\n\nfunc E() {}\n", "go")
    await _incremental(graph, {"s2"})
    assert _targets(graph, IMPORTS_FROM, "sub/cmd/main.go") == {"sub/x/s.go", "sub/x/extra.go"}
    await _same_as_full(graph)


@pytest.mark.asyncio
async def test_a_dotted_root_module_s_importer_is_selected(graph, index_file) -> None:
    """A root module named `example.com` is stored as `module:example/com` (module_ref): the selection must look for
    that name, or the importer misses the new file's edge until a full build (review)."""
    await _world(graph, index_file, {
        "r": ("app.go", b"package app\n\nfunc Root() {}\n"),
        "c": ("cmd/c/main.go", b"package main\n\nimport \"example.com\"\n\nfunc main() { app.Root() }\n"),
        "s": ("store/s.go", b"package store\n\nfunc S() {}\n"),
        "d": ("cmd/d/main.go", b"package main\n\nimport \"example.com/store\"\n\nfunc main() { store.S() }\n")})
    assert _targets(graph, IMPORTS_FROM, "cmd/c/main.go") == {"app.go"}
    await index_file("r2", "extra.go", b"package app\n\nfunc Extra() {}\n", "go")
    await _incremental(graph, {"r2"})
    assert _targets(graph, IMPORTS_FROM, "cmd/c/main.go") == {"app.go", "extra.go"}
    await _same_as_full(graph)
