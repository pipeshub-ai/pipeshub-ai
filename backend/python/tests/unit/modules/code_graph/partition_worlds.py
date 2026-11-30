"""Generated worlds and a reference partitioned build for the G-43 parity oracle (TC-3).

Per family (py, ts/js, go, rust, java/kotlin, c#, php, c/cpp) a small repo whose cross-file references straddle partition
boundaries: definitions after their use in path order, the same name in two directories, re-exports and barrels, split
packages, impls in another file, inheritance chains through imported bases, includes through headers with wrapper macros.

``partitioned_build`` is the reference for the bounded build's resolution core: path-ordered partitions of K files, the
incremental branch of ``build_code_graph_edges`` per partition (facts for the partition only), one shared build id.
Written first by the design reviewer (design/G43-review-r1-probes/partition_parity.py); it stays here until the product
code has a partition loop, which the same tests then drive.
"""
from __future__ import annotations

import logging
import random
from dataclasses import replace

from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.block_projection import (
    BlockProjectionContext,
    write_code_file_blocks_to_graph,
)
from app.modules.parsers.code_parser import CodeFileParser

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider

logging.disable(logging.WARNING)
LANG = {".py": "python", ".ts": "typescript", ".js": "javascript", ".go": "go", ".rs": "rust", ".java": "java",
        ".kt": "kotlin", ".cs": "csharp", ".php": "php", ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".cc": "cpp", ".hh": "cpp"}
PARSER = CodeFileParser()


def lang_of(path: str) -> str:
    return LANG["." + path.rsplit(".", 1)[1]]


# ---------------------------------------------------------------- generator: one repo per (family, seed)

def _dirs(rng: random.Random) -> list[str]:
    # Prefixes chosen so the user often sorts before the definer (aa < zz) and same names live in two dirs.
    pool = ["aa", "ab", "m", "zz", "zy", "core", "util", "app"]
    return rng.sample(pool, 4)


def gen_py(rng):  # noqa: ANN201
    d = _dirs(rng)
    f = {}
    base, mid, leaf = rng.sample(["Base", "Mid", "Leaf", "Node"], 3)
    f[f"{d[3]}/pkg/base.py"] = f"class {base}:\n    def run(self):\n        return 1\n    def stop(self):\n        return 0\n"
    f[f"{d[3]}/pkg/__init__.py"] = f"from .base import {base}\nfrom .helpers import helper\n"
    f[f"{d[3]}/pkg/helpers.py"] = "def helper():\n    return 2\n\ndef other():\n    return helper()\n"
    f[f"{d[1]}/mid.py"] = (f"from {d[3]}.pkg import {base}\n\nclass {mid}({base}):\n    def run(self):\n"
                           f"        return self.stop()\n")
    f[f"{d[0]}/leaf.py"] = (f"from {d[1]}.mid import {mid}\nfrom {d[3]}.pkg import helper\n\n"
                            f"class {leaf}({mid}):\n    def run(self):\n        helper()\n        return super().run()\n\n"
                            f"def main():\n    x = {leaf}()\n    x.run()\n    x.stop()\n    return helper()\n")
    # Same name defined twice: proximity / import decides.
    f[f"{d[2]}/helpers.py"] = "def helper():\n    return 3\n"
    # Binding chain through a file not in the partition: Service inherits an imported Base2 (and a 2nd Base2 exists).
    f[f"{d[3]}/svc.py"] = "from " + d[1] + ".base2 import Base2\n\nclass Service(Base2):\n    pass\n"
    f[f"{d[1]}/base2.py"] = "class Base2:\n    def ping(self):\n        return 1\n"
    f[f"{d[2]}/base2.py"] = "class Base2:\n    def ping(self):\n        return 2\n"
    f[f"{d[0]}/use_svc.py"] = "from " + d[3] + ".svc import Service\n\ndef f():\n    return Service().ping()\n"
    # Value imported through a package __init__ (type table of another file).
    f[f"{d[2]}/reg/__init__.py"] = "from " + d[2] + ".reg.registry import app_registry\n"
    f[f"{d[2]}/reg/registry.py"] = "class Apps:\n    def get_model(self, n):\n        return n\n\napp_registry = Apps()\n"
    f[f"{d[1]}/cache.py"] = "class Cache:\n    def get_model(self, n):\n        return None\n"
    f[f"{d[0]}/use_reg.py"] = "from " + d[2] + ".reg import app_registry\n\ndef run():\n    return app_registry.get_model('a')\n"
    if rng.random() < 0.5:
        f[f"{d[0]}/apps.py"] = f"from {d[2]}.helpers import helper\n\napps = None\n\ndef go():\n    return helper()\n"
    return f


def gen_ts(rng):  # noqa: ANN201
    d = _dirs(rng)
    ext = rng.choice([".ts", ".js"])
    f = {}
    cls = rng.choice(["Store", "Repo", "Cache"])
    f[f"{d[3]}/lib/impl{ext}"] = (f"export class {cls} {{\n  get(k) {{ return this.load(k); }}\n  load(k) {{ return k; }}\n}}\n"
                                  f"export function make() {{ return new {cls}(); }}\n")
    f[f"{d[3]}/lib/index{ext}"] = "export * from './impl';\nexport { util } from './util';\n"
    f[f"{d[3]}/lib/util{ext}"] = "export function util() { return 1; }\n"
    f[f"{d[0]}/main{ext}"] = (f"import {{ {cls}, make, util }} from '../{d[3]}/lib';\n"
                              f"export class Sub extends {cls} {{\n  get(k) {{ return super.get(k); }}\n}}\n"
                              f"export function run() {{ const s = make(); s.get(1); util(); return new Sub().get(2); }}\n")
    f[f"{d[1]}/util{ext}"] = "export function util() { return 2; }\n"
    f[f"{d[2]}/user{ext}"] = (f"import {{ run }} from '../{d[0]}/main';\nimport {{ util }} from '../{d[1]}/util';\n"
                              "export function go() { util(); return run(); }\n")
    return f


def gen_go(rng):  # noqa: ANN201
    d = _dirs(rng)
    f = {"go.mod": None}
    # One package split across two files (methods in a file sorting before the type).
    f[f"{d[3]}/store/a_methods.go"] = "package store\n\nfunc (s *Store) Get() int { return s.load() }\nfunc (s *Store) load() int { return 1 }\n"
    f[f"{d[3]}/store/z_type.go"] = "package store\n\ntype Store struct{}\n\nfunc New() *Store { return &Store{} }\n"
    f[f"{d[0]}/app/main.go"] = (f'package app\n\nimport "example.com/app/{d[3]}/store"\n\n'
                                "func Run() int { s := store.New(); return s.Get() }\n")
    f[f"{d[1]}/other/new.go"] = "package other\n\nfunc New() int { return 2 }\n"
    f[f"{d[0]}/app/z_helper.go"] = "package app\n\nfunc helper() int { return Run() }\n"
    return f


def gen_rust(rng):  # noqa: ANN201
    d = rng.choice(["aa", "zz"])
    f = {}
    f["core/src/lib.rs"] = "pub mod store;\npub mod row;\npub mod impls;\npub use row::Row;\n"
    f["core/src/store.rs"] = "pub trait Store { fn save(&self); }\n"
    f["core/src/row.rs"] = "pub struct Row {}\nimpl Row { pub fn new() -> Self { Row {} } pub fn push(&self) { self.save(); } }\n"
    f["core/src/impls.rs"] = "use crate::store::Store;\nuse crate::row::Row;\nimpl Store for Row { fn save(&self) {} }\n"
    f[f"{d}/src/main.rs"] = "use core::Row;\nuse core::store::Store;\n\nfn main() {\n    let r = Row::new();\n    r.push();\n    r.save();\n}\n"
    if rng.random() < 0.5:
        f["aux/src/lib.rs"] = "pub struct Row {}\nimpl Row { pub fn new() -> Self { Row {} } }\n"
    return f


def gen_java(rng):  # noqa: ANN201
    d = _dirs(rng)
    kt = rng.random() < 0.4
    f = {}
    f[f"{d[3]}/src/com/acme/base/Base.java"] = ("package com.acme.base;\n\npublic class Base {\n"
                                               "  public int run() { return 1; }\n  public static int util() { return 2; }\n}\n")
    # Same package in a second source root.
    f[f"{d[0]}/src/com/acme/base/Helper.java"] = ("package com.acme.base;\n\npublic class Helper {\n"
                                                 "  public int help() { return Base.util(); }\n}\n")
    f[f"{d[1]}/src/com/acme/app/Svc.java"] = ("package com.acme.app;\n\nimport com.acme.base.Base;\nimport com.acme.base.Helper;\n\n"
                                             "public class Svc extends Base {\n  @Override public int run() { return new Helper().help(); }\n"
                                             "  public int go() { return run() + Base.util(); }\n}\n")
    if kt:
        f[f"{d[2]}/src/com/acme/k/Use.kt"] = ("package com.acme.k\n\nimport com.acme.app.Svc\n\n"
                                              "fun use(): Int { val s = Svc()\n return s.go() }\n")
    f[f"{d[2]}/src/com/other/Base.java"] = "package com.other;\n\npublic class Base {\n  public int run() { return 3; }\n}\n"
    return f


def gen_cs(rng):  # noqa: ANN201
    d = _dirs(rng)
    f = {}
    f[f"{d[3]}/Lib/IHandler.cs"] = "namespace Acme.Lib\n{\n    public interface IHandler { int Handle(); }\n}\n"
    f[f"{d[0]}/Lib/Handler.cs"] = ("namespace Acme.Lib\n{\n    public class Handler : IHandler\n    {\n"
                                   "        public int Handle() { return Help(); }\n        public int Help() { return 1; }\n    }\n}\n")
    f[f"{d[1]}/App/Main.cs"] = ("using Acme.Lib;\n\nnamespace Acme.App\n{\n    public class Main\n    {\n"
                                "        public int Run() { var h = new Handler(); return h.Handle(); }\n    }\n}\n")
    f[f"{d[2]}/Other/Handler.cs"] = "namespace Acme.Other\n{\n    public class Handler\n    {\n        public int Handle() { return 2; }\n    }\n}\n"
    if rng.random() < 0.5:
        f[f"{d[1]}/GlobalUsings.cs"] = "global using Acme.Lib;\n"
    return f


def gen_php(rng):  # noqa: ANN201
    d = _dirs(rng)
    f = {}
    f[f"{d[3]}/src/Base.php"] = "<?php\nnamespace Acme;\n\nclass Base {\n    public function run() { return $this->stop(); }\n    public function stop() { return 1; }\n}\n"
    f[f"{d[0]}/src/Child.php"] = ("<?php\nnamespace Acme\\App;\n\nuse Acme\\Base;\n\nclass Child extends Base {\n"
                                  "    public function run() { return parent::run(); }\n}\n"
                                  "function main() { $c = new Child(); return $c->run(); }\n")
    f[f"{d[2]}/src/Base.php"] = "<?php\nnamespace Other;\n\nclass Base {\n    public function run() { return 2; }\n}\n"
    return f


def gen_c(rng):  # noqa: ANN201
    d = rng.sample(["aa", "zz", "m", "lib"], 3)
    cpp = rng.random() < 0.5
    h, c = (".hpp", ".cpp") if cpp else (".h", ".c")
    f = {}
    f[f"src/{d[2]}/m{h}"] = "#define W(n) deep(n)\n#define W2(n) W(n)\n"
    f[f"{d[2]}/inner{h}"] = "int deep(int x);\n"
    f[f"{d[2]}/outer{h}"] = '#include "inner' + h + '"\n#include "m' + h + '"\nint pad(void);\n'
    f[f"{d[2]}/deep{c}"] = '#include "inner' + h + '"\nint deep(int x) { return x; }\n'
    f[f"{d[1]}/deep{c}"] = "int deep(int x) { return -x; }\n"   # a second definition: include scope decides
    f[f"src/{d[2]}/m{h}"] = "#define W(n) deep(n)\n#define W2(n) W(n)\n"
    f[f"{d[2]}/m{h}"] = f[f"src/{d[2]}/m{h}"]
    f[f"{d[2]}/main{c}"] = ('#include "outer' + h + '"\nint run(void) { return deep(1); }\nint w(void) { return W2(3); }\n')
    f[f"{d[0]}/main{c}"] = (f'#include "{d[2]}/outer{h}"\n#define CALL(x) deep(x)\n'
                            "int run2(void) { return deep(1) + CALL(2); }\n")
    if cpp:
        f[f"{d[2]}/shape{h}"] = "class Shape { public: virtual int area(); int id(); };\n"
        f[f"{d[2]}/shape{c}"] = '#include "shape' + h + '"\nint Shape::area() { return id(); }\nint Shape::id() { return 1; }\n'
        f[f"{d[0]}/sq{c}"] = (f'#include "../{d[2]}/shape{h}"\nclass Sq : public Shape {{ public: int area(); }};\n'
                              "int Sq::area() { return id() * 2; }\nint use(Sq* s) { return s->area(); }\n")
    return f


def gen_govote(rng):  # noqa: ANN201
    """Go module path is a majority vote over the repo's imports; cmd/a imports an outside module whose tail names pkg/util."""
    f = {"go.mod": None, "pkg/util/u.go": "package util\n\nfunc U() int { return 1 }\n",
         "pkg/conf/c.go": "package conf\n\nfunc C() int { return 2 }\n",
         "cmd/a/a.go": 'package a\n\nimport "github.com/other/lib/pkg/util"\n\nfunc A() int { return util.U() }\n'}
    for i in range(rng.randint(2, 4)):
        f[f"cmd/z{i}/main.go"] = ('package main\n\nimport (\n\t"example.com/app/pkg/util"\n\t"example.com/app/pkg/conf"\n)\n\n'
                                  "func main() { util.U(); conf.C() }\n")
    return f


def gen_overloads(rng):  # noqa: ANN201
    """C++ overloads: two methods of one class share a name, and the index keeps one of them per (owner, name)."""
    f = {"lib/shape.hpp": "class Shape { public: virtual int area(int n); virtual int area(double d); int id(); };\n",
         "lib/shape.cpp": '#include "shape.hpp"\nint Shape::area(int n) { return id() + n; }\nint Shape::area(double d) { return id(); }\nint Shape::id() { return 1; }\n',
         "app/sq.cpp": ('#include "../lib/shape.hpp"\nclass Sq : public Shape { public: int area(int n); int area(double d); };\n'
                        "int Sq::area(int n) { return id() * n; }\nint Sq::area(double d) { return id(); }\n"
                        "int use(Sq* s) { return s->area(2) + s->area(1.5); }\n")}
    return f  # noqa: RET504


GENERATORS = {"overloads": gen_overloads, "govote": gen_govote, "py": gen_py, "ts": gen_ts, "go": gen_go, "rust": gen_rust, "java": gen_java, "cs": gen_cs,
              "php": gen_php, "c": gen_c}


# ---------------------------------------------------------------- projection

async def project(graph: FakeGraphProvider, files: dict[str, str | None]) -> None:
    for i, (path, text) in enumerate(sorted(files.items())):
        rid = f"r{i:03d}"
        graph.code_files[rid] = path
        if text is None:
            continue
        lang = lang_of(path)
        container = PARSER.parse_to_blocks(text.encode(), path.rsplit("/", 1)[-1], path, lang)
        graph.blobs[rid] = {"block_containers": container.model_dump(mode="json", exclude_none=True)}
        await write_code_file_blocks_to_graph(
            graph_provider=graph,
            context=BlockProjectionContext(org_id=ORG_ID, record_id=rid, record_group_id=GROUP_ID,
                                           connector_id="conn1", language=lang, file_path=path),
            block_containers=container)


def edge_rows(graph: FakeGraphProvider) -> dict[tuple, tuple]:
    out = {}
    for e in graph.code_edges():
        out[(e["_from"], e["_to"], e["relationshipType"])] = (e.get("confidence"), e.get("resolution"),
                                                              e.get("line"), e.get("context"))
    return out


# ---------------------------------------------------------------- partitioned build (design D3)

SHARED_BUILD_ID = "probe-shared-build"


async def partitioned_build(graph: FakeGraphProvider, k: int, *, stale_graph: bool = False, control: str = "") -> dict[tuple, list[tuple]]:
    """Returns key -> list of metas written (one per partition that wrote it)."""
    files = await eb._scan_repo_files(graph, ORG_ID, GROUP_ID)
    repo_paths = set(files.paths.values())
    ts_configs = await eb._load_ts_configs(graph, ORG_ID, files.paths)
    probe_index = await eb._index_blocks(graph, ORG_ID, GROUP_ID, files)
    order = sorted(probe_index.blocks_by_record, key=lambda r: probe_index.file_by_record.get(r, ""))
    if control == "hash-order":
        import hashlib
        order = sorted(order, key=lambda r: hashlib.sha1(r.encode()).hexdigest())
    written: dict[tuple, list[tuple]] = {}
    log = logging.getLogger("probe")
    for start in range(0, len(order), k):
        part = set(order[start:start + k])
        if control != "keep-index" or start == 0:
            index = await eb._index_blocks(graph, ORG_ID, GROUP_ID, files)   # partition state dropped
        builder = eb._Builder(index, ORG_ID, GROUP_ID, log, repo_paths, ts_configs)
        reresolve = set(part) if control in ("no-partners", "fresh-id+no-partners") else eb._with_impl_partners(index, set(part))
        with_blocks = {r for r in reresolve if r in index.blocks_by_record}
        unknown = await eb._load_facts(graph, index, ORG_ID, with_blocks, builder.result, log)
        reresolve -= unknown
        builder.track_unloaded(reresolve, set(reresolve))
        edges = eb._resolve(builder, index, reresolve)
        tried_b, tried_t, unreadable = set(), set(), set()
        while control != 'no-loop':   # copied from build_code_graph_edges' incremental loop
            unbound = {index.record_by_file.get(f) for f in builder.bindings_missing}
            unbound = {r for r in unbound if r in index.blocks_by_record} - reresolve - tried_b
            if unbound:
                unbound = eb._with_impl_partners(index, unbound) - reresolve - tried_b
            missing_types = set(builder.types_missing) - builder.types_loaded - tried_t
            tried_b |= unbound
            tried_t |= missing_types
            if unbound:
                unk = await eb._load_facts(graph, index, ORG_ID, unbound, builder.result, log)
                reresolve |= unbound - unk
                unreadable |= unk
            if missing_types - reresolve:
                readable = await eb._load_type_tables(graph, index, ORG_ID, missing_types - reresolve)
                unreadable |= missing_types - reresolve - readable
            stale = builder.readers_of(unreadable) & reresolve
            if not unbound and not missing_types and not stale:
                break
            reresolve -= stale
            loaded = (builder.types_loaded | missing_types | reresolve) - unreadable
            result = replace(builder.result)
            builder = eb._Builder(index, ORG_ID, GROUP_ID, log, repo_paths, ts_configs)
            builder.result = result
            builder.track_unloaded(reresolve, loaded)
            edges = eb._resolve(builder, index, reresolve)
        called = builder.called_field_records(edges)
        known = (called & reresolve) | await eb._load_type_tables(graph, index, ORG_ID, called - reresolve)
        edges = builder.tag_callback_calls(edges, known)
        if stale_graph:
            if control not in ("fresh-id", "fresh-id+no-partners"):
                builder.build_id = SHARED_BUILD_ID
            await graph.batch_upsert_node_relations([builder.edge_document(kk, mm, 0) for kk, mm in edges])
            await eb._write_external_refs(graph, builder, index, reresolve, eb._no_fence)
            await eb._delete_previous_edges(graph, ORG_ID, GROUP_ID, eb._source_keys_for(index, reresolve),
                                            builder.build_id)
        for key, meta in edges:
            doc = builder.edge_document(key, meta, 0)
            written.setdefault(key, []).append((doc.get("confidence"), doc.get("resolution"), doc.get("line"),
                                                doc.get("context")))
    return written


async def whole_build(graph: FakeGraphProvider) -> dict[tuple, tuple]:
    await eb.build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph)
    return edge_rows(graph)


async def one(family: str, seed: int, ks: list[int], *, stale: bool = False, control: str = "") -> list[str]:
    files = GENERATORS[family](random.Random(seed))
    g_whole = FakeGraphProvider()
    await project(g_whole, files)
    want = await whole_build(g_whole)
    problems = []
    for k in ks:
        g = FakeGraphProvider()
        if stale:   # a previous build of a different state of the same repo: contents shuffled across same-kind paths
            rng = random.Random(seed * 7 + k)
            old = dict(files)
            by_ext: dict[str, list[str]] = {}
            for pth, txt in files.items():
                if txt is not None:
                    by_ext.setdefault(pth.rsplit(".", 1)[1], []).append(pth)
            for group in by_ext.values():
                texts = [files[x] for x in group]
                rng.shuffle(texts)
                old.update(zip(group, texts))
            await project(g, old)
            await whole_build(g)
        await project(g, files)
        written = await partitioned_build(g, k, stale_graph=stale, control=control)
        if stale:   # compare what the graph now holds
            final = edge_rows(g)
            written = {kk: [vv] for kk, vv in final.items()}
        got_keys = set(written)
        missing = set(want) - got_keys
        extra = got_keys - set(want)
        meta_diff = {key for key in got_keys & set(want) if any(m != want[key] for m in written[key])}
        conflicts = {key for key, ms in written.items() if len(set(ms)) > 1}
        if missing or extra or meta_diff or conflicts:
            def name(node):  # noqa: ANN202
                coll, _, key = node.partition("/")
                b = g.blocks.get(key)  # noqa: B023
                return f"{g.code_files.get(b['recordId'])}::{b.get('qualifiedName')}" if b else g.code_files.get(key, node)  # noqa: B023
            fmt = lambda ks_: "; ".join(sorted(f"{name(a)} -{r}-> {name(b)}" for a, b, r in ks_))  # noqa: E731
            problems.append(f"{family} seed={seed} K={k} whole={len(want)} missing={len(missing)} extra={len(extra)} "
                            f"meta={len(meta_diff)} conflicts={len(conflicts)}\n  missing: {fmt(missing)}\n"
                            f"  extra: {fmt(extra)}\n  meta: {fmt(meta_diff)}"
                            + "".join(f"\n    {name(a)}-{r}->{name(b)} whole={want.get((a, b, r))} parts={written[(a, b, r)]}"
                                      for a, b, r in sorted(meta_diff | conflicts)))
    return problems




async def prepass_build(graph: FakeGraphProvider, batch: int, part: int, spill_dir: str | None = None,
                        cache_bytes: int = 2_000, budget=None) -> dict[tuple, tuple]:
    """The product's partitioned build (pre-pass + partitions), final graph state; spilled when ``spill_dir`` is given."""
    from app.modules.code_graph.partitioned_build import build_partitioned_edges
    from app.modules.code_graph.symbol_store import ScratchStore
    store = ScratchStore(spill_dir, cache_bytes) if spill_dir else None
    try:
        await build_partitioned_edges(
            graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph,
            batch_files=batch, partition_files=part, scratch=store, budget=budget,
            scratch_factory=(lambda: ScratchStore(spill_dir, cache_bytes)) if spill_dir else None)
    finally:
        if store:
            store.close()
    return {k: v for k, v in edge_rows(graph).items()}  # noqa: C416


async def prepass_problems(family: str, seed: int, batch: int, part: int, spill_dir: str | None = None,
                           budget=None) -> list[str]:
    files = GENERATORS[family](random.Random(seed))
    whole_graph = FakeGraphProvider()
    await project(whole_graph, files)
    want = await whole_build(whole_graph)
    graph = FakeGraphProvider()
    await project(graph, files)
    got = await prepass_build(graph, batch, part, spill_dir, budget=budget)
    missing, extra = set(want) - set(got), set(got) - set(want)
    meta = {k for k in set(want) & set(got) if want[k] != got[k]}
    if not (missing or extra or meta):
        return []
    return [f"{family} seed={seed} B={batch} K={part} whole={len(want)} missing={len(missing)} extra={len(extra)} meta={len(meta)}"]
