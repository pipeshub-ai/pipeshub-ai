"""An incremental build leaves the graph a full build would when a repo-wide Go module vote, a go.mod, or a class's
heritage (base list, Ruby include/extend, Go embedding) changes in a file other files' edges depend on: on each build
path (in process, partitioned, bounded), with the vote kept on the sync point between builds."""
from collections.abc import Iterator

import pytest

from app.modules.code_graph import bounded_build
from app.modules.code_graph.block_projection import (
    changed_heritage,
    drop_code_file_blocks,
)
from app.modules.code_graph.bounded_build import build_repo_edges
from app.modules.code_graph.build_budget import BuildBudget
from app.modules.code_graph.build_state import BuildStateStore, sync_point_key_for
from app.modules.code_graph.deleted_files import defined_names
from app.modules.code_graph.edge_builder import (
    EdgeBuildResult,
    _vote_kept,
    _Withheld,
    build_code_graph_edges,
)
from app.modules.code_graph.partitioned_build import build_partitioned_edges
from app.modules.code_graph.repo_globals import RepoGlobals
from app.modules.code_graph.symbol_store import ScratchStore

from .conftest import GROUP_ID, ORG_ID
from .sync_point_fakes import FakeSyncPoints
from .test_incremental_equivalence import describe


def _edges(graph) -> set[tuple[str, str, str]]:
    return {(e["_from"], e["_to"], e["relationshipType"], str(e.get("resolution"))) for e in graph.code_edges()}


VOTE: dict = {}


@pytest.fixture(autouse=True)
def _clear_vote() -> Iterator[None]:
    yield
    VOTE.clear()


async def _full(graph) -> None:
    result = await build_code_graph_edges(graph_provider=graph, facts_source=graph, org_id=ORG_ID, record_group_id=GROUP_ID)
    VOTE["last"] = getattr(result, "go_modules", None)  # as settle_built would keep it on the sync point


def _prior() -> dict:
    return {"prior_go_modules": VOTE.get("last")}


async def _assert_incremental_is_full(graph, touched) -> int:
    result = await build_code_graph_edges(graph_provider=graph, facts_source=graph, org_id=ORG_ID,
                                          record_group_id=GROUP_ID, touched_record_ids=set(touched), **_prior())
    incremental = _edges(graph)
    await _full(graph)
    full = _edges(graph)
    assert incremental == full, "\n".join(
        [f"- {line}" for line in describe(graph, incremental - full)]
        + [f"+ {line}" for line in describe(graph, full - incremental)])
    return result.files_reresolved


async def _world(graph, index_file, files, language) -> None:
    for record_id, (path, src) in files.items():
        await index_file(record_id, path, src, language)
    await _full(graph)
    graph.changed_names.clear()   # projected longer ago than the changedNames TTL: no first-projection mark helps the edit


# ---- Go -------------------------------------------------------------------------------------------------------------

GO_FLIP = {
    "s": ("store/store.go", b"package store\n\nfunc New() {}\n"),
    "u": ("util/util.go", b"package util\n\nfunc U() {}\n"),
    "c": ("cfg/cfg.go", b"package cfg\n\nfunc C() {}\n"),
    # Imports example.com/app/store: under the first vote that is not this repo.
    "m": ("cmd/m/main.go", b"package main\n\nimport \"example.com/app/store\"\n\nfunc main() { store.New() }\n"),
    # An external module whose tails name two repo folders: it wins the first vote 2-1.
    "n": ("cmd/n/main.go", b"package main\n\nimport (\n\t\"other.org/x/store\"\n\t\"other.org/x/util\"\n)\n\n"
                           b"func main() { store.New(); util.U() }\n"),
    "p": ("cmd/p/main.go", b"package main\n\nfunc main() {}\n"),
}


@pytest.mark.asyncio
async def test_go_an_edit_that_flips_the_module_vote_rebinds_unchanged_importers(graph, index_file) -> None:
    graph.code_files["gomod"] = "go.mod"
    await _world(graph, index_file, GO_FLIP, "go")
    # p now imports two more example.com/app packages: example.com/app wins 3-2.
    await index_file("p", "cmd/p/main.go", b"package main\n\nimport (\n\t\"example.com/app/util\"\n\t\"example.com/app/cfg\"\n)\n\n"
                                          b"func main() { util.U(); cfg.C() }\n", "go")
    await _assert_incremental_is_full(graph, {"p"})


@pytest.mark.asyncio
async def test_go_an_added_go_mod_binds_unchanged_importers(graph, index_file) -> None:
    files = {k: v for k, v in GO_FLIP.items() if k in ("s", "m")}
    await _world(graph, index_file, files, "go")
    graph.code_files["gomod"] = "go.mod"
    await _assert_incremental_is_full(graph, {"gomod"})


@pytest.mark.asyncio
async def test_go_a_removed_go_mod_unbinds_unchanged_importers(graph, index_file) -> None:
    graph.code_files["gomod"] = "go.mod"
    files = {k: v for k, v in GO_FLIP.items() if k in ("s", "m")}
    await _world(graph, index_file, files, "go")
    del graph.code_files["gomod"]
    # A deleted record reaches a build as names only (deleted_files); go.mod defines none.
    result = await build_code_graph_edges(graph_provider=graph, facts_source=graph, org_id=ORG_ID,
                                          record_group_id=GROUP_ID, touched_record_ids=set(), **_prior())
    incremental = _edges(graph)
    await _full(graph)
    assert incremental == _edges(graph), result


# ---- Ruby -----------------------------------------------------------------------------------------------------------

RUBY = {
    "g": ("lib/greeter.rb", b"module Greeter\n  def greet; end\nend\n"),
    "w": ("lib/waver.rb", b"module Waver\n  def greet; end\nend\n"),
    "u": ("app/user.rb", b"class User\n  def run\n    greet\n  end\nend\n"),
    "x": ("app/user_ext.rb", b"class User\n  include Waver\nend\n"),
    "s": ("app/svc.rb", b"class Svc\n  def call\n    User.new.greet\n  end\nend\n"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("ext", [b"class User\n  include Greeter\nend\n", b"class User\nend\n",
                                 b"class User\n  extend Greeter\nend\n"],
                         ids=["include-swapped", "include-removed", "include-to-extend"])
async def test_ruby_a_reopened_class_changing_its_mixins_rebinds_other_files(graph, index_file, ext) -> None:
    await _world(graph, index_file, RUBY, "ruby")
    await index_file("x", "app/user_ext.rb", ext, "ruby")
    await _assert_incremental_is_full(graph, {"x"})


@pytest.mark.asyncio
async def test_ruby_a_superclass_change_rebinds_a_subclass_caller(graph, index_file) -> None:
    files = {
        "a": ("lib/a.rb", b"class A\n  def ping; end\nend\n"),
        "b": ("lib/b.rb", b"class B\n  def ping; end\nend\n"),
        "c": ("app/c.rb", b"class C < A\nend\n"),
        "d": ("app/d.rb", b"class D < C\nend\n"),
        "u": ("app/use.rb", b"class Use\n  def run\n    D.new.ping\n  end\nend\n"),
    }
    await _world(graph, index_file, files, "ruby")
    await index_file("c", "app/c.rb", b"class C < B\nend\n", "ruby")
    await _assert_incremental_is_full(graph, {"c"})


# ---- Python / TypeScript / Java: a base change two hops away (caller -> subclass -> changed class) -----------------

PY = {
    "i0": ("pkg/__init__.py", b""),
    "b1": ("pkg/base1.py", b"class Base1:\n    def ping(self):\n        pass\n"),
    "b2": ("pkg/base2.py", b"class Base2:\n    def ping(self):\n        pass\n"),
    "sv": ("pkg/svc.py", b"from pkg.base1 import Base1\nfrom pkg.base2 import Base2\n\n\nclass Service(Base1):\n    pass\n"),
    "sb": ("pkg/sub.py", b"from pkg.svc import Service\n\n\nclass Sub(Service):\n    pass\n"),
    "us": ("pkg/use.py", b"from pkg.sub import Sub\n\n\ndef run():\n    return Sub().ping()\n"),
    "ud": ("pkg/direct.py", b"from pkg.svc import Service\n\n\ndef run(s: Service):\n    return s.ping()\n"),
}


# A base order swap (Python MRO), a same-name base from another module, a grandparent in a folder sorting after the base's.
PY_MI_SUB = {
    "i0": ("pkg/__init__.py", b""),
    "a": ("pkg/a.py", b"class A:\n    def ping(self):\n        pass\n"),
    "b": ("pkg/b.py", b"class B:\n    def ping(self):\n        pass\n"),
    "sv": ("pkg/svc.py", b"from pkg.a import A\nfrom pkg.b import B\n\n\nclass S(A, B):\n    pass\n"),
    "sb": ("pkg/sub.py", b"from pkg.svc import S\n\n\nclass Sub(S):\n    pass\n"),
    "us": ("pkg/use.py", b"from pkg.sub import Sub\n\n\ndef run():\n    return Sub().ping()\n"),
}
PY_SAMENAME = {
    "i0": ("pkg/__init__.py", b""),
    "b1": ("pkg/base1.py", b"class Base:\n    def ping(self):\n        pass\n"),
    "b2": ("pkg/base2.py", b"class Base:\n    def ping(self):\n        pass\n"),
    "sv": ("pkg/svc.py", b"from pkg import base1, base2\n\n\nclass Service(base1.Base):\n    pass\n"),
    "sb": ("pkg/sub.py", b"from pkg.svc import Service\n\n\nclass Sub(Service):\n    pass\n"),
    "us": ("pkg/use.py", b"from pkg.sub import Sub\n\n\ndef run():\n    return Sub().ping()\n"),
}
PY_GP = {
    "i0": ("pkg/__init__.py", b""),
    "i1": ("zcore/__init__.py", b""),
    "r1": ("zcore/root1.py", b"class Root1:\n    def ping(self):\n        pass\n"),
    "r2": ("zcore/root2.py", b"class Root2:\n    def ping(self):\n        pass\n"),
    "b1": ("pkg/base1.py", b"from zcore.root1 import Root1\n\n\nclass Base1(Root1):\n    pass\n"),
    "b2": ("pkg/base2.py", b"from zcore.root2 import Root2\n\n\nclass Base2(Root2):\n    pass\n"),
    "sv": ("app/svc.py", b"from pkg.base1 import Base1\nfrom pkg.base2 import Base2\n\n\nclass Service(Base1):\n    pass\n"),
    "sb": ("app/sub.py", b"from app.svc import Service\n\n\nclass Sub(Service):\n    pass\n"),
    "us": ("app/use.py", b"from app.sub import Sub\n\n\ndef run():\n    return Sub().ping()\n"),
}
PY_IMPORT_SWAP = {**PY_SAMENAME, "sv": ("pkg/svc.py", b"from pkg.base1 import Base\n\n\nclass Service(Base):\n    pass\n")}
PY_ALIAS = {**PY, "sv": ("pkg/svc.py", b"from pkg.base1 import Base1 as Left\nfrom pkg.base2 import Base2 as Right\n\n\n"
                                       b"class Service(Left):\n    pass\n")}
PY_EDITS = {
    "python-import-only-swap": (PY_IMPORT_SWAP, "sv", "pkg/svc.py", (b"pkg.base1", b"pkg.base2")),
    "python-aliased-base": (PY_ALIAS, "sv", "pkg/svc.py", (b"Service(Left)", b"Service(Right)")),
    "python-base-order": (PY_MI_SUB, "sv", "pkg/svc.py", (b"S(A, B)", b"S(B, A)")),
    "python-same-name-base-other-module": (PY_SAMENAME, "sv", "pkg/svc.py", (b"base1.Base", b"base2.Base")),
    "python-grandparent-other-folder": (PY_GP, "sv", "app/svc.py", (b"Service(Base1)", b"Service(Base2)")),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(PY_EDITS))
async def test_python_a_base_list_edit_rebinds_callers_through_a_subclass(graph, index_file, case) -> None:
    files, rid, path, (old, new) = PY_EDITS[case]
    await _world(graph, index_file, files, "python")
    await index_file(rid, path, files[rid][1].replace(old, new), "python")
    await _assert_incremental_is_full(graph, {rid})


@pytest.mark.asyncio
async def test_python_a_base_change_rebinds_callers_through_a_subclass(graph, index_file) -> None:
    await _world(graph, index_file, PY, "python")
    await index_file("sv", "pkg/svc.py", PY["sv"][1].replace(b"Service(Base1)", b"Service(Base2)"), "python")
    await _assert_incremental_is_full(graph, {"sv"})


TS = {
    "b1": ("src/base1.ts", b"export class Base1 {\n  ping(): void {}\n}\n"),
    "b2": ("src/base2.ts", b"export class Base2 {\n  ping(): void {}\n}\n"),
    "sv": ("src/svc.ts", b"import { Base1 } from './base1';\nimport { Base2 } from './base2';\n\n"
                         b"export class Service extends Base1 {}\n"),
    "sb": ("src/sub.ts", b"import { Service } from './svc';\n\nexport class Sub extends Service {}\n"),
    "us": ("src/use.ts", b"import { Sub } from './sub';\n\nexport function run(): void {\n  new Sub().ping();\n}\n"),
    "ud": ("src/direct.ts", b"import { Service } from './svc';\n\nexport function run(s: Service): void {\n  s.ping();\n}\n"),
}


@pytest.mark.asyncio
async def test_typescript_a_base_change_rebinds_callers_through_a_subclass(graph, index_file) -> None:
    await _world(graph, index_file, TS, "typescript")
    await index_file("sv", "src/svc.ts", TS["sv"][1].replace(b"extends Base1", b"extends Base2"), "typescript")
    await _assert_incremental_is_full(graph, {"sv"})


JAVA = {
    "b1": ("src/main/java/com/acme/Base1.java", b"package com.acme;\n\npublic class Base1 {\n  public void ping() {}\n}\n"),
    "b2": ("src/main/java/com/acme/Base2.java", b"package com.acme;\n\npublic class Base2 {\n  public void ping() {}\n}\n"),
    "sv": ("src/main/java/com/acme/Service.java", b"package com.acme;\n\npublic class Service extends Base1 {}\n"),
    "sb": ("src/main/java/com/acme/Sub.java", b"package com.acme;\n\npublic class Sub extends Service {}\n"),
    "us": ("src/main/java/com/acme/Use.java",
           b"package com.acme;\n\npublic class Use {\n  void run() {\n    new Sub().ping();\n  }\n}\n"),
    "ud": ("src/main/java/com/acme/Direct.java",
           b"package com.acme;\n\npublic class Direct {\n  void run(Sub s) {\n    s.ping();\n  }\n}\n"),
}


@pytest.mark.asyncio
async def test_java_a_base_change_rebinds_callers_through_a_subclass(graph, index_file) -> None:
    await _world(graph, index_file, JAVA, "java")
    await index_file("sv", "src/main/java/com/acme/Service.java",
                     JAVA["sv"][1].replace(b"extends Base1", b"extends Base2"), "java")
    await _assert_incremental_is_full(graph, {"sv"})


GO_EMBED = {
    "a": ("pets/a.go", b"package pets\n\ntype A struct{}\n\nfunc (A) Ping() {}\n"),
    "b": ("pets/b.go", b"package pets\n\ntype B struct{}\n\nfunc (B) Ping() {}\n"),
    "c": ("pets/c.go", b"package pets\n\ntype C struct {\n\tA\n}\n"),
    "u": ("pets/use.go", b"package pets\n\nfunc Run(c C) { c.Ping() }\n"),
}


@pytest.mark.asyncio
async def test_go_an_embedding_change_rebinds_a_promoted_call(graph, index_file) -> None:
    graph.code_files["gomod"] = "go.mod"
    await _world(graph, index_file, GO_EMBED, "go")
    await index_file("c", "pets/c.go", b"package pets\n\ntype C struct {\n\tB\n}\n", "go")
    await _assert_incremental_is_full(graph, {"c"})


class _Headroom:
    def available(self) -> int:
        return 12_000


async def _partitioned(graph, tmp, touched, source=None, **kw) -> EdgeBuildResult:
    store = ScratchStore(str(tmp), 2_000)
    try:
        return await build_partitioned_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=source or graph,
                                             batch_files=2, partition_files=2, touched_record_ids=set(touched), deleted_names=set(),
                                             scratch=store, budget=BuildBudget(source=_Headroom(), share=0.5, floor_bytes=1),
                                             prior_go_modules=VOTE.get("last"), **kw)
    finally:
        store.close()


async def _bounded(graph, tmp, touched, monkeypatch, force_bounded) -> EdgeBuildResult:
    """Through bounded_build with a BuildState carrying the stored vote (in process, or forced to the partitioned path)."""
    state = await BuildStateStore(FakeSyncPoints(), None).read_or_empty(ORG_ID, GROUP_ID)
    state = state._replace(go_modules=VOTE.get("last"))
    if force_bounded:
        monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 10**12)
    return await build_repo_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=set(touched),
                                  deleted_names=set(), facts_source=graph, state=state, directory=str(tmp),
                                  budget=BuildBudget(source=_Headroom(), share=0.5, floor_bytes=1) if force_bounded else None)


async def _check(graph, run) -> EdgeBuildResult:
    result = await run()
    incremental = _edges(graph)
    await _full(graph)
    full = _edges(graph)
    assert incremental == full, "\n".join([f"- {line}" for line in describe(graph, incremental - full)]
                                          + [f"+ {line}" for line in describe(graph, full - incremental)])
    return result


P_EDIT = b"package main\n\nimport (\n\t\"example.com/app/util\"\n\t\"example.com/app/cfg\"\n)\n\nfunc main() { util.U(); cfg.C() }\n"

CASES = {
    "go-flip": (GO_FLIP, "go", True, ("p", "cmd/p/main.go", P_EDIT)),
    "go-mod-added": ({k: GO_FLIP[k] for k in ("s", "m")}, "go", "add", ("gomod", None, None)),
    "go-embed": (GO_EMBED, "go", True, ("c", "pets/c.go", b"package pets\n\ntype C struct {\n\tB\n}\n")),
    "ruby-include-swap": (RUBY, "ruby", False, ("x", "app/user_ext.rb", b"class User\n  include Greeter\nend\n")),
    "python-subclass": (PY, "python", False, ("sv", "pkg/svc.py", PY["sv"][1].replace(b"Service(Base1)", b"Service(Base2)"))),
    **{name: (files, "python", False, (rid, path, files[rid][1].replace(*edit)))
       for name, (files, rid, path, edit) in PY_EDITS.items()},
    "java-same-package": (JAVA, "java", False, ("sv", JAVA["sv"][0], JAVA["sv"][1].replace(b"extends Base1", b"extends Base2"))),
}


async def _setup(graph, index_file, case) -> set[str]:
    files, lang, gomod, (rid, path, src) = CASES[case]
    if gomod is True:
        graph.code_files["gomod"] = "go.mod"
    await _world(graph, index_file, files, lang)
    if gomod == "add":
        graph.code_files["gomod"] = "go.mod"
    else:
        await index_file(rid, path, src, lang)
    return {rid}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(CASES))
async def test_partitioned_incremental_is_full(graph, index_file, tmp_path, case) -> None:
    touched = await _setup(graph, index_file, case)
    await _check(graph, lambda: _partitioned(graph, tmp_path, touched))


@pytest.mark.asyncio
@pytest.mark.parametrize("force_bounded", [False, True], ids=["in-process", "bounded"])
@pytest.mark.parametrize("case", ["go-flip", "go-mod-added", "ruby-include-swap"])
async def test_bounded_build_passes_the_stored_vote(graph, index_file, tmp_path, monkeypatch, case, force_bounded) -> None:
    touched = await _setup(graph, index_file, case)
    result = await _check(graph, lambda: _bounded(graph, tmp_path, touched, monkeypatch, force_bounded))
    assert bool(result.store) is force_bounded, result.store   # the path the case means was taken


@pytest.mark.asyncio
async def test_an_absent_stored_vote_selects_nothing_extra_and_an_unchanged_one_neither(graph, index_file) -> None:
    graph.code_files["gomod"] = "go.mod"
    await _world(graph, index_file, GO_FLIP, "go")
    body = b"package main\n\nfunc main() { }\n// x\n"
    await index_file("p", "cmd/p/main.go", body, "go")
    kw = {"graph_provider": graph, "facts_source": graph, "org_id": ORG_ID, "record_group_id": GROUP_ID, "touched_record_ids": {"p"}}
    absent = await build_code_graph_edges(**kw, prior_go_modules=None)
    same = await build_code_graph_edges(**kw, prior_go_modules=VOTE["last"])
    assert absent.files_reresolved == same.files_reresolved == 1, (absent.files_reresolved, same.files_reresolved)


@pytest.mark.asyncio
async def test_the_vote_round_trips_through_the_sync_point() -> None:
    points, store = FakeSyncPoints(), None
    store = BuildStateStore(points, None)
    await store.mark_requested(ORG_ID, "c", GROUP_ID, 100)
    start = await store.begin(ORG_ID, "c", GROUP_ID, "l1")
    assert start.go_modules is None                      # first build after the upgrade: nothing kept
    result = EdgeBuildResult(go_modules={"": "example.com/app", "tools": "example.com/tools"})
    assert await store.settle_built(ORG_ID, GROUP_ID, lease_token="l1", start=start, started_at_ms=500,
                                    advance_watermark=True, full=False, result=result)
    point = points.points[sync_point_key_for(GROUP_ID)]
    assert isinstance(point["edgeBuildGoModules"], str)   # Neo4j holds no map property
    assert (await store.read(ORG_ID, GROUP_ID)).go_modules == result.go_modules
    start = await store.begin(ORG_ID, "c", GROUP_ID, "l2")
    assert await store.settle_failed(ORG_ID, GROUP_ID, lease_token="l2", now_ms=600, error=RuntimeError("x"))
    assert (await store.read(ORG_ID, GROUP_ID)).go_modules == result.go_modules   # a failed build keeps the last good vote
    start = await store.begin(ORG_ID, "c", GROUP_ID, "l3")
    assert await store.settle_built(ORG_ID, GROUP_ID, lease_token="l3", start=start, started_at_ms=700,
                                    advance_watermark=True, full=False, result=EdgeBuildResult())
    assert (await store.read(ORG_ID, GROUP_ID)).go_modules == result.go_modules   # a build with no vote to report keeps it
    for bad in ("{not json", "[1]", '{"a": 1}', 7):
        point["edgeBuildGoModules"] = bad
        assert (await store.read(ORG_ID, GROUP_ID)).go_modules is None
    point["edgeBuildGoModules"] = "{}"                   # a repo without Go keeps an empty vote, not "unknown"
    assert (await store.read(ORG_ID, GROUP_ID)).go_modules == {}


# ---- the shapes a narrower rule misses: include->extend of one module, a grandparent's method, the root package --------

@pytest.mark.asyncio
async def test_ruby_include_to_extend_of_the_same_module(graph, index_file) -> None:
    files = {**RUBY, "x": ("app/user_ext.rb", b"class User\n  include Greeter\nend\n")}
    await _world(graph, index_file, files, "ruby")
    await index_file("x", "app/user_ext.rb", b"class User\n  extend Greeter\nend\n", "ruby")
    await _assert_incremental_is_full(graph, {"x"})


@pytest.mark.asyncio
async def test_python_the_method_comes_from_a_grandparent_of_the_swapped_base(graph, index_file) -> None:
    files = {
        "i0": ("pkg/__init__.py", b""),
        "r1": ("pkg/root1.py", b"class Root1:\n    def ping(self):\n        pass\n"),
        "r2": ("pkg/root2.py", b"class Root2:\n    def ping(self):\n        pass\n"),
        "b1": ("pkg/base1.py", b"from pkg.root1 import Root1\n\n\nclass Base1(Root1):\n    pass\n"),
        "b2": ("pkg/base2.py", b"from pkg.root2 import Root2\n\n\nclass Base2(Root2):\n    pass\n"),
        "sv": ("pkg/svc.py", b"from pkg.base1 import Base1\nfrom pkg.base2 import Base2\n\n\nclass Service(Base1):\n    pass\n"),
        "sb": ("pkg/sub.py", b"from pkg.svc import Service\n\n\nclass Sub(Service):\n    pass\n"),
        "us": ("pkg/use.py", b"from pkg.sub import Sub\n\n\ndef run():\n    return Sub().ping()\n"),
    }
    await _world(graph, index_file, files, "python")
    await index_file("sv", "pkg/svc.py", files["sv"][1].replace(b"Service(Base1)", b"Service(Base2)"), "python")
    await _assert_incremental_is_full(graph, {"sv"})


@pytest.mark.asyncio
async def test_go_an_added_go_mod_binds_an_importer_of_the_root_package(graph, index_file) -> None:
    files = {
        "r": ("lib.go", b"package app\n\nfunc Root() {}\n"),
        "s": ("store/store.go", b"package store\n\nfunc New() {}\n"),
        "m": ("cmd/m/main.go", b"package main\n\nimport (\n\t\"example.com/app\"\n\t\"example.com/app/store\"\n)\n\n"
                               b"func main() { app.Root(); store.New() }\n"),
        "k": ("cmd/k/main.go", b"package main\n\nimport \"example.com/app/store\"\n\nfunc main() { store.New() }\n"),
        "z": ("cmd/z/main.go", b"package main\n\nimport \"example.com/app\"\n\nfunc main() { app.Root() }\n"),
    }
    await _world(graph, index_file, files, "go")
    graph.code_files["gomod"] = "go.mod"
    await _assert_incremental_is_full(graph, {"gomod"})


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["delete", "rename-class"])
async def test_python_an_intermediate_class_removed_rebinds_a_caller_through_a_subclass(graph, index_file, edit) -> None:
    await _world(graph, index_file, PY, "python")
    if edit == "delete":
        names = await defined_names(graph, ORG_ID, "sv")
        await graph.delete_blocks_for_records(["sv"])
        graph.code_files.pop("sv", None)
        graph.blobs.pop("sv", None)
        graph.referenced_names.pop("sv", None)
        touched = set()
    else:
        names = set()
        await index_file("sv", "pkg/svc.py", PY["sv"][1].replace(b"class Service(Base1)", b"class Other(Base1)"), "python")
        touched = {"sv"}
    await build_code_graph_edges(graph_provider=graph, facts_source=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                 touched_record_ids=touched, deleted_names=names, prior_go_modules={})
    incremental = _edges(graph)
    await _full(graph)
    assert incremental == _edges(graph), "\n".join([f"- {line}" for line in describe(graph, incremental - _edges(graph))]
                                                   + [f"+ {line}" for line in describe(graph, _edges(graph) - incremental)])


# ---- the vote kept while every Go file is held (an unreadable Go file: no Go edge is written under that vote) ------

def test_a_held_vote_keeps_the_stored_one() -> None:
    stored, taken = {"": "example.com/app"}, {"": "other.org/x"}
    assert _vote_kept(RepoGlobals(go_modules=taken, held=frozenset({"m"})), stored) == stored
    assert _vote_kept(RepoGlobals(go_modules=taken, held=frozenset({"m"})), None) is None   # nothing to store
    assert _vote_kept(RepoGlobals(go_modules=taken), stored) == taken
    assert _vote_kept(RepoGlobals(), stored) == {}                                         # no Go left: an empty vote


@pytest.mark.asyncio
async def test_a_build_holding_the_go_files_reports_the_stored_vote(graph, index_file, tmp_path) -> None:
    graph.code_files["gomod"] = "go.mod"
    await _world(graph, index_file, GO_FLIP, "go")
    stored = VOTE["last"]
    await index_file("p", "cmd/p/main.go", P_EDIT, "go")      # flips the vote
    kw = {"graph_provider": graph, "org_id": ORG_ID, "record_group_id": GROUP_ID, "touched_record_ids": {"p"}, "prior_go_modules": stored}
    held = await build_code_graph_edges(**kw, facts_source=_Withheld(graph, {"n"}), dry_run=True)
    assert held.go_modules == stored
    assert (await _partitioned(graph, tmp_path, {"p"}, _Withheld(graph, {"n"}), dry_run=True)).go_modules == stored
    taken = await build_code_graph_edges(**kw, facts_source=graph, dry_run=True)
    assert taken.go_modules != stored and taken.go_modules


# ---- the marks projection writes ----------------------------------------------------------------------------------

def _block(key, *bases, context=None, type_args=None, bound=None) -> dict:
    return {"_key": key, "pendingEdges": [{"relation": "INHERITS", "toName": b, "context": context, "typeArgs": type_args,
                                           "boundTo": bound} for b in bases]}


def test_heritage_marks_only_a_changed_base_list() -> None:
    assert changed_heritage([_block("c", "A")], [_block("c", "A")]) == set()               # a body edit
    assert changed_heritage([_block("c", "A")], [_block("c", "B")]) == {"heritage-changed:A", "heritage-changed:B"}
    assert changed_heritage([_block("c", "M")], [_block("c", "M", context="extend")]) == {"heritage-changed:M"}
    assert changed_heritage([_block("c", "A")], [_block("d", "A")]) == {"heritage-changed:A"}  # renamed: removed + added
    assert changed_heritage([_block(None, "A"), _block(None, "B")], ()) == {"heritage-changed:A", "heritage-changed:B"}
    assert changed_heritage([_block("c", "A", "B")], [_block("c", "B", "A")]) == {"heritage-changed:A", "heritage-changed:B"}
    assert changed_heritage((), [_block("c", "A")]) == set()                                # a first projection
    assert changed_heritage([_block("c", "A")], [_block("c", "A", type_args=1)]) == {"heritage-changed:A"}  # C# arity
    # Only the import binding the base's name moved; an aliased base also marks its declared name.
    assert changed_heritage([_block("c", "A", bound=["m1", "A"])], [_block("c", "A", bound=["m2", "A"])]) == {"heritage-changed:A"}
    assert changed_heritage([_block("c", "L", bound=["m", "A"])], [_block("c", "R", bound=["m", "B"])]) == {
        "heritage-changed:L", "heritage-changed:A", "heritage-changed:R", "heritage-changed:B"}


@pytest.mark.asyncio
async def test_dropping_a_files_blocks_marks_its_bases(graph, index_file) -> None:
    await index_file("sv", "pkg/svc.py", PY["sv"][1], "python")
    await drop_code_file_blocks(graph, "sv")
    assert "heritage-changed:Base1" in graph.changed_names["sv"]["changedNames"]


@pytest.mark.asyncio
async def test_a_first_projection_marks_no_heritage(graph, index_file) -> None:
    await index_file("c", "app/c.rb", b"class C < A\n  include M\nend\n", "ruby")
    assert not any(n.startswith("heritage-changed:") for n in graph.changed_names.get("c", {}).get("changedNames", []))
