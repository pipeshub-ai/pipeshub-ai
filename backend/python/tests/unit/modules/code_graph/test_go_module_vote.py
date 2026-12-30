"""A Go module path is voted over the repo's imports, so every build step must vote over all of them.

``cmd/a`` imports a module outside the repo whose tail names a repo folder (``github.com/other/lib/pkg/util``); the
repo's own imports (``example.com/app/pkg/util``) outvote it. A build that resolves only ``cmd/a`` used to vote over
that one import alone and bind it to the repo's ``pkg/util``.
"""
import pytest

from app.modules.code_graph.edge_builder import build_code_graph_edges

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import edge_rows, project

WORLD = {
    "go.mod": None,
    "pkg/util/u.go": "package util\n\nfunc U() int { return 1 }\n",
    "pkg/conf/c.go": "package conf\n\nfunc C() int { return 2 }\n",
    "cmd/a/a.go": 'package a\n\nimport "github.com/other/lib/pkg/util"\n\nfunc A() int { return util.U() }\n',
    **{f"cmd/z{i}/main.go": ('package main\n\nimport (\n\t"example.com/app/pkg/util"\n\t"example.com/app/pkg/conf"\n)\n\n'
                             "func main() { util.U(); conf.C() }\n") for i in range(3)},
}


async def _build(graph: FakeGraphProvider, touched: set[str] | None = None) -> None:
    await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                 facts_source=graph, touched_record_ids=touched)


def _names(graph: FakeGraphProvider) -> set[tuple[str, str]]:
    def where(node: str) -> str:
        block = graph.blocks.get(node.partition("/")[2])
        return graph.code_files.get(block["recordId"] if block else node.partition("/")[2], node)
    return {(where(a), where(b)) for a, b, _ in edge_rows(graph)}


@pytest.mark.asyncio
async def test_the_repos_own_imports_outvote_an_outside_module_in_a_whole_build() -> None:
    graph = FakeGraphProvider()
    await project(graph, WORLD)
    await _build(graph)
    edges = _names(graph)
    assert ("cmd/z0/main.go", "pkg/util/u.go") in edges, "world is vacuous: the repo's own import must resolve"
    assert ("cmd/a/a.go", "pkg/util/u.go") not in edges


@pytest.mark.asyncio
async def test_an_incremental_build_of_the_outside_importer_alone_binds_nothing_new() -> None:
    """Fails on base 44e9aa0d0: the touched file voted alone and its outside import bound to the repo's pkg/util."""
    graph = FakeGraphProvider()
    await project(graph, WORLD)
    await _build(graph)
    whole = edge_rows(graph)
    touched = {rid for rid, path in graph.code_files.items() if path == "cmd/a/a.go"}
    await _build(graph, touched)
    assert edge_rows(graph) == whole


@pytest.mark.asyncio
async def test_a_record_left_out_of_a_vote_read_is_read_again_before_the_vote_is_taken() -> None:
    from types import SimpleNamespace

    from app.modules.code_graph.facts_source import RecordFacts
    from app.modules.code_graph.repo_globals import _go_specifiers

    index = SimpleNamespace(
        rows={f"b{i}": SimpleNamespace(record_id=f"r{i}") for i in range(3)},
        family_by_block={f"b{i}": "go" for i in range(3)})

    def facts(i: int) -> RecordFacts:
        out = RecordFacts()
        out.pending_edges = {f"b{i}": [{"relation": "IMPORTS_FROM", "toName": f"mod/{i}"}]}
        return out

    reads: list[set[str]] = []

    class Flaky:
        async def load(self, _org: str, ids: set[str]) -> dict[str, RecordFacts]:
            reads.append(set(ids))
            return {r: facts(int(r[1:])) for r in ids if not (r == "r1" and len(reads) == 1)}     # r1 fails the first read only

    assert await _go_specifiers(index, "o", Flaky()) == ({"mod/0", "mod/1", "mod/2"}, frozenset(), frozenset())
    assert reads == [{"r0", "r1", "r2"}, {"r1"}]
