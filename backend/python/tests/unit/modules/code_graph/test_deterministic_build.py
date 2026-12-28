"""Building the same repo twice gives the same edges, whatever order its blocks are met in.

The block scan runs in `_key` order, and a block's key hashes its record id, so indexing a repo again (new
record ids) meets its blocks in another order. Every tie below -- overloads sharing a name, a name imported
twice, two methods of one name on one line -- must go the same way every time. Each run takes fresh record
ids and projects the files in a shuffled order; one more runs in a process with another PYTHONHASHSEED, so
iterating a set of strings cannot pick a winner either.
"""
import asyncio
import hashlib
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from app.modules.code_graph.block_projection import (
    BlockProjectionContext,
    write_code_file_blocks_to_graph,
)
from app.modules.code_graph.edge_builder import build_code_graph_edges
from app.modules.parsers.code_parser import CodeFileParser

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider

LANGUAGES = {"py": "python", "ts": "typescript", "js": "javascript", "java": "java", "cs": "csharp",
             "cpp": "cpp", "hpp": "cpp", "go": "go", "rs": "rust", "php": "php"}
FILES = {
    # Python: `helper` imported from two modules; the later import is the binding the calls see.
    "py/a.py": "def helper():\n    return 1\n",
    "py/b.py": "def helper():\n    return 2\n",
    "py/main.py": "from py.a import helper\n\nX = 1\n\nfrom py.b import helper\n\n\ndef go():\n    return helper()\n",
    "py/late.py": ("from py.a import helper\n\n\ndef go():\n    return helper()\n\n\n"
                   "from py.b import helper\n\n\ndef go2():\n    return helper()\n"),
    # Python: a package re-exports `helper` twice; its last import is what `from py.reexp import helper` gets.
    "py/reexp/__init__.py": "from py.a import helper\n\n\ndef between():\n    return 0\n\n\nfrom py.b import helper\n",
    "py/use_reexp.py": "from py.reexp import helper\n\n\ndef go():\n    return helper()\n",
    # Python: `except ImportError:` is a fallback; the package re-exports the `try` branch's import.
    "py/fallback/__init__.py": "try:\n    from py.a import helper\nexcept ImportError:\n    from py.b import helper\n",
    "py/use_fallback.py": "from py.fallback import helper\n\n\ndef go():\n    return helper()\n",
    # Python: a function's or a class's own import of `helper` is no package binding.
    "py/lazy/__init__.py": ("from py.a import helper\n\n\ndef _lazy():\n    from py.b import helper\n    return helper()\n"
                            "\n\nclass C:\n    from py.b import helper\n"),
    "py/use_lazy.py": "from py.lazy import helper\n\n\ndef go():\n    return helper()\n",
    # Python: a star re-export of two same-named definitions, overload stubs, a test-file twin.
    "py/pkg/__init__.py": "from py.pkg.x import *\nfrom py.pkg.y import *\n",
    "py/pkg/x.py": "def run():\n    return 1\n\n\nclass K:\n    def m(self):\n        return 1\n",
    "py/pkg/y.py": "def run():\n    return 2\n\n\nclass K:\n    def m(self):\n        return 2\n",
    "py/shape.py": ("from typing import overload\n\n\nclass Shape:\n    @overload\n    def area(self, x: int) -> int: ...\n"
                    "    @overload\n    def area(self, x: str) -> str: ...\n    def area(self, x):\n        return x\n"),
    "py/use.py": ("from py.pkg import run, K\nfrom py.shape import Shape\n\n\nclass Sub(K):\n    def m(self):\n"
                  "        return super().m()\n\n\ndef go(k: K, s: Shape):\n    s.area(1)\n    k.m()\n    return run()\n"),
    "py/tests/test_use.py": "def helper():\n    return 9\n\n\ndef test_x():\n    return helper()\n",
    # TypeScript: overload signatures, a class with one method name twice on a line, a barrel of two modules.
    "web/shape.ts": ("export class Shape {\n  area(x: number): number;\n  area(x: string): string;\n"
                     "  area(x: any): any { return x; }\n}\nexport function make(): number;\n"
                     "export function make(a: number): number;\nexport function make(a?: number): number { return 1; }\n"),
    # Box.get twice: the runtime keeps the later one; the build's pick is arbitrary, only required to be stable.
    "web/dup.ts": "export class Box { get() { return 1; } get() { return 2; } }\nexport function use(b: Box) { return b.get(); }\n",
    "web/a.ts": "export function helper() { return 1; }\nexport class Base { run() { return 1; } stop() {} }\n",
    "web/b.ts": "export function helper() { return 2; }\nexport class Base { run() { return 2; } stop() {} }\n",
    "web/index.ts": "export * from './a';\nexport * from './b';\n",
    "web/main.ts": ("import { Shape, make } from './shape';\nimport { helper, Base } from './index';\n"
                    "export class Child extends Base { run() { this.stop(); return super.run(); } }\n"
                    "export function go(s: Shape) { make(); helper(); return s.area(1); }\n"),
    "js/a.js": "function helper() { return 1; }\nmodule.exports = { helper };\n",
    "js/main.js": "const a = require('./a');\nfunction go() { return a.helper(); }\nmodule.exports = { go };\n",
    # Java and C#: overloads share (class, name).
    "src/main/java/com/x/Util.java": ("package com.x;\n\npublic class Util {\n  public int f(int a) { return a; }\n"
                                      "  public int f(String s) { return 1; }\n  public int f(int a, int b) { return a; }\n}\n"),
    "src/main/java/com/x/Main.java": "package com.x;\n\npublic class Main {\n  public int go(Util u) { return u.f(1); }\n}\n",
    "src/main/java/com/x/Sub.java": ("package com.x;\n\npublic class Sub extends Util {\n"
                                     "  @Override\n  public int f(int a) { return 0; }\n}\n"),
    "cs/Util.cs": ("namespace X {\n  public class Util {\n    public int F(int a) { return a; }\n"
                   "    public int F(string s) { return 1; }\n  }\n}\n"),
    "cs/Main.cs": "namespace X {\n  public class Main {\n    public int Go(Util u) { return u.F(1); }\n  }\n}\n",
    "cc/util.hpp": "class Util {\n public:\n  int f(int a);\n  int f(const char* s);\n};\n",
    "cc/util.cpp": "#include \"util.hpp\"\nint Util::f(int a) { return a; }\nint Util::f(const char* s) { return 1; }\n",
    "cc/main.cpp": "#include \"util.hpp\"\nint go(Util& u) { return u.f(1); }\n",
    "rs/src/lib.rs": "pub mod a;\npub mod b;\npub mod foo;\npub mod t;\npub mod run;\npub use a::helper;\n",
    # Rust: an inherent `run` and a trait's `run` on one type; the inherent method is the one called.
    "rs/src/foo.rs": "pub struct Foo;\nimpl Foo { pub fn run(&self) -> i32 { 1 } }\n",
    "rs/src/t.rs": "use crate::foo::Foo;\npub trait T { fn run(&self) -> i32; }\nimpl T for Foo { fn run(&self) -> i32 { 4 } }\n",
    "rs/src/run.rs": "use crate::foo::Foo;\nfn go(f: Foo) -> i32 { f.run() }\n",
    "rs/src/a.rs": "pub fn helper() -> i32 { 1 }\npub struct S;\nimpl S { pub fn run(&self) -> i32 { 1 } }\n",
    "rs/src/b.rs": "pub fn helper() -> i32 { 2 }\npub struct S;\nimpl S { pub fn run(&self) -> i32 { 3 } }\n",
    "rs/src/main.rs": "use crate::a::S;\nuse crate::helper;\nfn main() { let s = S; s.run(); helper(); }\n",
}


async def _edges(salt: str, seed: int, touched: tuple[str, ...] = (), *, bounded_dir: str | None = None, cache: int = 2_000) -> set[str]:
    """The code edges of a build, named by file and qualified name (record ids differ run to run). With *touched*,
    an incremental build of those files follows the full one."""
    graph, parser = FakeGraphProvider(), CodeFileParser()
    files = list(FILES.items())
    random.Random(seed).shuffle(files)
    for path, source in files:
        # Hashed, as a uuid4 is not in path order: the records are met in another order every run.
        language, record_id = LANGUAGES[path.rsplit(".", 1)[1]], hashlib.sha1(f"{salt}-{path}".encode()).hexdigest()
        container = parser.parse_to_blocks(source.encode(), path.rsplit("/", 1)[-1], path, language)
        graph.code_files[record_id] = path
        graph.blobs[record_id] = {"block_containers": container.model_dump(mode="json", exclude_none=True)}
        await write_code_file_blocks_to_graph(
            graph_provider=graph,
            context=BlockProjectionContext(org_id=ORG_ID, record_id=record_id, record_group_id=GROUP_ID,
                                           connector_id="conn1", language=language, file_path=path),
            block_containers=container,
        )
    if bounded_dir is not None:
        # The bounded build: its symbol tables in a scratch store behind a tiny cache, one file to a unit.
        from app.modules.code_graph.partitioned_build import build_partitioned_edges
        from app.modules.code_graph.symbol_store import ScratchStore
        store = ScratchStore(bounded_dir, cache)
        try:
            await build_partitioned_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph,
                                          batch_files=1, partition_files=1, scratch=store)
        finally:
            store.close()
    else:
        await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph)
    if touched and bounded_dir is None:
        await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph,
                                     touched_record_ids={rid for rid, p in graph.code_files.items() if p in touched})

    def name(node: str) -> str:
        block = graph.blocks.get(node.partition("/")[2])
        return f"{graph.code_files[block['recordId']]}::{block['qualifiedName']}@{block.get('startLine')}" if block \
            else graph.code_files.get(node.partition("/")[2], node)

    return {f"{name(e['_from'])} -{e['relationshipType']}/{e.get('resolution')}-> {name(e['_to'])}"
            for e in graph.code_edges()}


def _diff(want: set[str], got: set[str]) -> str:
    return "missing: " + "; ".join(sorted(want - got)) + "\nextra: " + "; ".join(sorted(got - want))


async def test_the_same_repo_indexed_again_builds_the_same_edges() -> None:
    want = await _edges("first", 0)
    for run in range(1, 9):
        got = await _edges(f"again{run}", run)
        assert got == want, f"run {run}\n{_diff(want, got)}"


@pytest.mark.parametrize("cache", [2_000, 50_000_000], ids=["evicting", "everything-hot"])
async def test_the_bounded_build_breaks_every_tie_as_the_whole_build_does(tmp_path, cache) -> None:
    """The symbol tables of a bounded build are in a scratch store, scanned in the same hash order: its lists are put in source order
    there too, so it builds the whole build's edges, run after run."""
    want = await _edges("first", 0)
    for run in range(4):
        got = await _edges(f"bounded{run}", run, bounded_dir=str(tmp_path), cache=cache)
        assert got == want, f"run {run}\n{_diff(want, got)}"


async def test_the_ties_go_to_the_body_the_first_definition_and_the_last_import() -> None:
    import re
    edges = {re.sub(r"@-?\d+|@None", "", edge) for edge in await _edges("first", 0)}      # the pinned names carry no line
    assert {
        "py/main.py::function:go -CALLS/import-binding-> py/b.py::function:helper",
        "py/late.py::function:go2 -CALLS/import-binding-> py/b.py::function:helper",
        "py/use_reexp.py::function:go -CALLS/import-binding-> py/b.py::function:helper",
        "py/use_lazy.py::function:go -CALLS/import-binding-> py/a.py::function:helper",
        "py/use_fallback.py::function:go -CALLS/import-binding-> py/a.py::function:helper",
        "rs/src/run.rs::function:go -CALLS/receiver-type-> rs/src/foo.rs::method:Foo.run",
        "src/main/java/com/x/Main.java::method:Main.go -CALLS/receiver-type-> src/main/java/com/x/Util.java::method:Util.f",
        "cs/Main.cs::method:X.Main.Go -CALLS/receiver-type-> cs/Util.cs::method:X.Util.F",
        "web/main.ts::function:go -CALLS/receiver-type-> web/shape.ts::method:Shape.area#3",
    } <= edges


async def test_an_incremental_build_keeps_the_full_builds_edges() -> None:
    for run in range(4):
        want = await _edges(f"inc{run}", run)
        got = await _edges(f"inc{run}", run, ("py/late.py", "py/main.py", "py/reexp/__init__.py", "py/use_reexp.py"))
        assert got == want, f"run {run}\n{_diff(want, got)}"


@pytest.mark.timeout(120)
def test_another_hash_seed_builds_the_same_edges() -> None:
    backend = Path(__file__).resolve().parents[4]
    script = ("import asyncio, json\nfrom tests.unit.modules.code_graph.test_deterministic_build import _edges\n"
              "print(json.dumps(sorted(asyncio.run(_edges('first', 0)))))\n")
    runs = []
    for seed in ("1", "2"):
        proc = subprocess.run([sys.executable, "-c", script], cwd=backend, check=False, capture_output=True,
                              text=True, env={**os.environ, "PYTHONHASHSEED": seed})
        assert proc.returncode == 0, proc.stderr
        runs.append(set(json.loads(proc.stdout.splitlines()[-1])))
    assert runs[0] == runs[1], _diff(*runs)
    assert runs[0] == asyncio.run(_edges("first", 0)), "a subprocess build differs from an in-process one"
