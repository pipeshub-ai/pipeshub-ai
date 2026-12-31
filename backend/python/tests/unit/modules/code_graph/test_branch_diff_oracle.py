"""CG34 equivalence oracle: a branch's graph (base graph + stored diff) equals a full build of the branch as its own repo.

Each seed grows a Python repo M0 (the merge-base), then a base B = M0 + 0-3 edits and a branch X = M0 + 1-4 edits. The
three-dot target is B with the files X changed since M0 applied (added, modified, deleted). Truth is a fresh full
build of that target. The branch view is B's graph plus a diff: the changed paths are classified against B's live
records (``classify_changes``), projected onto a copy of B's graph and built incrementally, and the diff between the
two (``diff_from_rows``) goes through the stored format (``encode``/``decode``) before ``merged_edges`` applies it.
Edges are compared by path and qualified name, so record ids may differ; blocks by path, name, content and refs.

What this does not cover yet (later slices): the dry-run sink that will replace the incremental build on a copy,
paging, access checks, real stores, languages other than Python. CG34_ORACLE_SEEDS widens the search.
"""
import copy
import hashlib
import json
import os
import random

import pytest

from app.modules.code_graph.block_projection import (
    BlockProjectionContext,
    write_code_file_blocks_to_graph,
)
from app.modules.code_graph.branch_diff import (
    ChangeStatus,
    DiffHeader,
    LiveFile,
    PathChange,
    classify_changes,
    decode,
    diff_from_rows,
    encode,
    merged_edges,
)
from app.modules.code_graph.deleted_files import defined_names
from app.modules.code_graph.edge_builder import build_code_graph_edges
from app.modules.parsers.code_parser import CodeFileParser

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .test_incremental_equivalence import Repo

SEEDS = range(int(os.environ.get("CG34_ORACLE_SEEDS", "30")))
BRANCH = "feat/x"


def _path(mod: str) -> str:
    return f"pkg/{mod}.py"


def _sha(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


async def _project(graph: FakeGraphProvider, parser: CodeFileParser, record_id: str, path: str, source: str) -> None:
    container = parser.parse_to_blocks(source.encode(), path.rsplit("/", 1)[-1], path, "python")
    graph.code_files[record_id] = path
    graph.blobs[record_id] = {"block_containers": container.model_dump(mode="json", exclude_none=True)}
    await write_code_file_blocks_to_graph(
        graph_provider=graph,
        context=BlockProjectionContext(org_id=ORG_ID, record_id=record_id, record_group_id=GROUP_ID,
                                       connector_id="conn1", language="python", file_path=path),
        block_containers=container,
    )


async def _full(parser: CodeFileParser, files: dict[str, str]) -> FakeGraphProvider:
    graph = FakeGraphProvider()
    for path, source in files.items():
        await _project(graph, parser, f"rec-{path}", path, source)
    await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph)
    return graph


def _sources(repo: Repo) -> dict[str, str]:
    return {_path(m): repo.source(m) for m in repo.modules}


def _three_dot(merge_base: dict[str, str], branch: dict[str, str]) -> list[PathChange]:
    out = []
    for path in sorted(merge_base.keys() | branch.keys()):
        if path not in branch:
            out.append(PathChange(ChangeStatus.DELETED, path))
        elif path not in merge_base:
            out.append(PathChange(ChangeStatus.ADDED, path, sha=_sha(branch[path])))
        elif merge_base[path] != branch[path]:
            out.append(PathChange(ChangeStatus.MODIFIED, path, sha=_sha(branch[path])))
    return out


class _View:
    """Blocks, paths and edges of one graph, keyed so two graphs with different record ids compare."""

    def __init__(self, blocks: dict[str, dict], paths: dict[str, str], edges: list[dict]) -> None:
        self.blocks, self.paths, self.edges = blocks, paths, edges

    def node(self, node_id: str) -> str:
        collection, _, key = node_id.partition("/")
        if collection == "blocks":
            block = self.blocks.get(key)
            return f"{self.paths.get(block['recordId'], '?')}::{block.get('qualifiedName')}" if block else f"?{node_id}"
        return self.paths.get(key, f"?{node_id}")

    def edge_set(self) -> set[tuple]:
        return {(self.node(e["_from"]), self.node(e["_to"]), e["relationshipType"], str(e.get("resolution")),
                 str(e.get("confidence")), str(e.get("line"))) for e in self.edges}

    def block_set(self) -> set[tuple]:
        return {(self.paths.get(b["recordId"], "?"), b.get("qualifiedName"), b.get("contentHash"),
                 json.dumps(b.get("externalRefs"), sort_keys=True, default=str)) for b in self.blocks.values()}


def _graph_view(graph: FakeGraphProvider) -> _View:
    return _View(dict(graph.blocks), dict(graph.code_files), list(graph.edges))


def branch_view(base: FakeGraphProvider, stored: bytes) -> _View:
    """Base graph + stored diff, by the format's rules only."""
    diff = decode(stored)
    replaced = diff.replaced_records()
    diff_blocks = {b["_key"]: b for b in diff.rows.get("blocks", [])}
    blocks = {k: b for k, b in base.blocks.items() if b["recordId"] not in replaced}
    blocks.update(diff_blocks)
    blocks.update({b["_key"]: b for b in diff.block_overrides})
    paths = {r: p for r, p in base.code_files.items() if r not in set(diff.deleted_records)}
    paths.update({f.record_id: f.path for f in diff.files})

    def record_of(key: str) -> str | None:
        block = base.blocks.get(key) or diff_blocks.get(key)
        return block.get("recordId") if block else None

    return _View(blocks, paths, merged_edges(base.edges, diff, record_of))


async def build_branch_diff(base: FakeGraphProvider, parser: CodeFileParser, changes: list[PathChange],
                            branch_files: dict[str, str], base_files: dict[str, str]) -> bytes:
    """The reference diff build: the branch's changes applied to a copy of the base graph, then diffed against it."""
    live = {path: LiveFile(f"rec-{path}", _sha(src)) for path, src in base_files.items()}
    classified = classify_changes(changes, live, record_group_id=GROUP_ID, branch=BRANCH)
    after = copy.deepcopy(base)
    deleted_names: set[str] = set()
    for record_id in classified.deleted.values():
        deleted_names |= await defined_names(after, ORG_ID, record_id)
        await after.delete_blocks_for_records([record_id])
        after.code_files.pop(record_id, None)
        after.blobs.pop(record_id, None)
        after.referenced_names.pop(record_id, None)
    for f in classified.files:
        await _project(after, parser, f.record_id, f.path, branch_files[f.path])
    touched = {f.record_id for f in classified.files}
    if touched or classified.deleted:
        await build_code_graph_edges(graph_provider=after, org_id=ORG_ID, record_group_id=GROUP_ID,
                                     touched_record_ids=touched, deleted_names=deleted_names, facts_source=after)
    header = DiffHeader(org_id=ORG_ID, connector_id="conn1", record_group_id=GROUP_ID, branch=BRANCH,
                        branch_head="h", merge_base="m", base_commit="b", base_generation=1,
                        parser_versions={"python": "x"})
    diff = diff_from_rows(
        header, classified.files, classified.deleted,
        before_blocks=base.blocks.values(), after_blocks=after.blocks.values(),
        before_edges=base.edges, after_edges=after.edges,
        rows={"blocks": [b for b in after.blocks.values() if b["recordId"] in touched],
              "codeFiles": [{"_key": f.record_id, "filePath": f.path} for f in classified.files]},
        parsed={f.record_id: after.blobs[f.record_id] for f in classified.files},
    )
    return encode(diff)


def _forked(m0: Repo, seed: int) -> Repo:
    repo = copy.deepcopy(m0)
    repo.rng = random.Random(seed)
    return repo


@pytest.mark.parametrize("seed", SEEDS)
async def test_branch_view_equals_a_full_build_of_the_branch(seed: int) -> None:
    rng = random.Random(seed)
    parser = CodeFileParser()
    m0 = Repo(rng)
    base_repo, branch_repo = _forked(m0, seed * 2 + 1), _forked(m0, seed * 2 + 2)
    for _ in range(rng.randint(0, 3)):
        base_repo.edit()
    for _ in range(rng.randint(1, 4)):
        branch_repo.edit()
    merge_base, base_files, branch_files = _sources(m0), _sources(base_repo), _sources(branch_repo)
    changes = _three_dot(merge_base, branch_files)
    target = dict(base_files)
    for change in changes:
        if change.status is ChangeStatus.DELETED:
            target.pop(change.path, None)
        else:
            target[change.path] = branch_files[change.path]

    base = await _full(parser, base_files)
    stored = await build_branch_diff(base, parser, changes, branch_files, base_files)
    got, want = branch_view(base, stored), _graph_view(await _full(parser, target))
    edges_got, edges_want = got.edge_set(), want.edge_set()
    assert edges_got == edges_want, (
        f"seed {seed}: changes {[(c.status.value, c.path) for c in changes]}\n"
        f"missing: {sorted(edges_want - edges_got)}\nextra: {sorted(edges_got - edges_want)}")
    assert got.block_set() == want.block_set(), f"seed {seed}: blocks differ"


async def test_the_oracle_sees_structural_edges_and_a_kept_edge_whose_resolution_changes() -> None:
    """A fixed case the random repos may miss: a modified file's class keeps its methods (structural edges carried), and
    an unchanged caller's edge into it keeps its key while its meaning may change (tombstone + add by meaning)."""
    parser = CodeFileParser()
    base_files = {
        "pkg/__init__.py": "",
        "pkg/svc.py": "class Service:\n    def ping(self):\n        return 1\n\n    def pong(self):\n        return 2\n",
        "pkg/use.py": "from pkg.svc import Service\n\n\ndef run():\n    return Service().ping()\n",
    }
    branch_files = {**base_files,
                    "pkg/svc.py": "class Service:\n    def ping(self):\n        return 3\n\n\ndef ping():\n    return 4\n"}
    changes = _three_dot(base_files, branch_files)
    base = await _full(parser, base_files)
    stored = await build_branch_diff(base, parser, changes, branch_files, base_files)
    got, want = branch_view(base, stored), _graph_view(await _full(parser, branch_files))
    assert any(rel == "METHOD" or rel == "CONTAINS" for _, _, rel, *_ in want.edge_set())
    assert got.edge_set() == want.edge_set()
    assert got.block_set() == want.block_set()
