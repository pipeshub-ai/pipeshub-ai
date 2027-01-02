"""CG13 binding cases from the implementation review: JNI names and heads, pybind11 registrations (comments, holder
types, submodules), the Python consumer only through a package of this repo, removals in incremental builds."""
import pytest

from app.modules.code_graph.edge_builder import build_code_graph_edges
from app.modules.parsers.code_parser.bindings import jni_demangle

from .conftest import GROUP_ID, ORG_ID
from .test_bindings_pybind import _binding_calls, _binds, _facts, _words
from .test_import_binding import _build

C = (b"#include <jni.h>\nJNIEXPORT jint JNICALL Java_com_example_Calc_add(JNIEnv *env, jobject self, jint a, jint b)"
     b" { return a + b; }\n")


def test_a_jni_name_ending_in_a_separator_is_no_key() -> None:
    assert jni_demangle("Java_com_example_Calc_") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("java", [
    b"package com.example;\nclass Calc {\n  int add(int a, int b) { String s = \"native\"; return 0; }\n}\n",     # R2
    b"package com.example;\nclass Calc {\n  int /* not native */ add(int a, int b) { return 0; }\n}\n",           # R3
], ids=["word-in-body", "word-in-comment"])
async def test_native_only_as_a_modifier(graph, index_file, java) -> None:
    await index_file("j", "src/Calc.java", java, "java")
    await index_file("c", "jni/calc.c", C, "c")
    await _build(graph)
    assert _binds(graph) == set()


@pytest.mark.asyncio
async def test_package_after_a_licence_header(graph, index_file) -> None:
    java = b"/*\n * Copyright 2026\n */\npackage com.example;\nclass Calc {\n  native int add(int a, int b);\n}\n"
    await index_file("j", "src/Calc.java", java, "java")
    await index_file("c", "jni/calc.c", C, "c")
    await _build(graph)
    assert _binds(graph) == {("function:Java_com_example_Calc_add", "method:Calc.add")}


def test_nested_submodules_keep_their_parent_prefix() -> None:
    src = (b"int mul(int a, int b) { return a * b; }\nPYBIND11_MODULE(example, m) {\n"
           b"  auto a = m.def_submodule(\"a\");\n  auto b = a.def_submodule(\"b\");\n  b.def(\"mul\", &mul);\n}\n")
    assert ("py:example.a.b.mul", "mul", None) in _facts(src, "src/ext.cpp")


def test_only_the_registered_class_method_is_marked() -> None:
    src = (b"struct Pet { void bark() {} };\nstruct Dog { void bark() {} };\n"
           b"PYBIND11_MODULE(example, m) {\n  py::class_<Pet>(m, \"Pet\").def(\"bark\", &Pet::bark);\n}\n")
    words = _words(src, "src/ext.cpp")
    assert words.get("method:Pet.bark") == ["binds:py:example.Pet.bark"]
    assert "method:Dog.bark" not in words


@pytest.mark.asyncio
async def test_resolving_registration_targets_moves_no_build_counter(graph, index_file) -> None:
    body = b"int add(int a, int b) { return a + b; }\n"
    await index_file("cpp", "src/ext.cpp", body + b"PYBIND11_MODULE(example, m) {\n  m.def(\"gone\", &gone);\n}\n", "cpp")
    with_reg = await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph)
    await index_file("cpp", "src/ext.cpp", body + b"PYBIND11_MODULE(example, m) {\n  m.def(\"add\", &add);\n}\n", "cpp")
    without = await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph)
    assert (with_reg.unresolved, with_reg.external_refs, with_reg.ambiguous_skipped) == \
        (without.unresolved, without.external_refs, without.ambiguous_skipped)


@pytest.mark.asyncio
@pytest.mark.parametrize("js", [b"import example from 'example';\nexport function run() { return example.add(1, 2); }\n",
                                b"import * as example from 'example';\nexport function run() { return example.add(1, 2); }\n",
                                b"const example = require('example');\nfunction run() { return example.add(1, 2); }\n",
                                b"import { add } from 'example';\nexport function run() { return add(1, 2); }\n"])
async def test_a_javascript_call_never_takes_a_python_binding(graph, index_file, js) -> None:
    await index_file("cpp", "src/ext.cpp", b"int add(int a, int b) { return a + b; }\n"
                     b"PYBIND11_MODULE(example, m) {\n  m.def(\"add\", &add);\n}\n", "cpp")
    await index_file("js", "web/run.js", js, "javascript")
    await _build(graph)
    assert _binding_calls(graph) == set()


@pytest.mark.asyncio
async def test_a_module_imported_from_its_package(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", b"int add(int a, int b) { return a + b; }\n"
                     b"PYBIND11_MODULE(_core, m) {\n  m.def(\"add\", &add);\n}\n", "cpp")
    await index_file("pkg", "mypkg/util.py", b"def helper():\n    return 1\n", "python")
    await index_file("py", "app/run.py", b"from mypkg import _core\n\ndef run():\n    return _core.add(1, 2)\n", "python")
    await _build(graph)
    assert _binding_calls(graph) == {("function:run", "function:add", "py:_core.add")}


def _ext(body: bytes) -> bytes:
    return (b"#include <pybind11/pybind11.h>\nnamespace py = pybind11;\nint add(int a, int b) { return a + b; }\n"
            b"int norm(int a) { return a; }\nstruct Pet { void bark() {} };\n" + body)


RUN = b"import example\n\ndef run():\n    return example.add(1, 2)\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"  // m.def(\"add\", &add);\n", b"  /* m.def(\"add\", &add); */\n",
                                  b"  /*\n  m.def(\"add\", &add);\n  */\n"], ids=["line", "block", "multiline"])
async def test_a_commented_out_registration_is_no_binding(graph, index_file, body) -> None:
    await index_file("cpp", "src/ext.cpp", _ext(b"PYBIND11_MODULE(example, m) {\n" + body + b"}\n"), "cpp")
    await index_file("py", "pkg/run.py", RUN, "python")
    await _build(graph)
    assert _binding_calls(graph) == set()
    assert not _words(_ext(b"PYBIND11_MODULE(example, m) {\n" + body + b"}\n"), "src/ext.cpp")


def test_a_comment_marker_in_a_string_hides_no_registration() -> None:
    src = _ext(b"PYBIND11_MODULE(example, m) {\n  m.doc() = \"see // docs\";\n  m.def(\"add\", &add);\n}\n")
    assert ("py:example.add", "add", None) in _facts(src, "src/ext.cpp")


def test_a_comment_with_other_characters_keeps_the_registration_offsets() -> None:
    src = _ext("// é ü\nPYBIND11_MODULE(example, m) {\n  m.def(\"add\", &add);\n}\n".encode())
    assert ("py:example.add", "add", None) in _facts(src, "src/ext.cpp")


def test_a_holder_type_class_is_read() -> None:
    src = _ext(b"PYBIND11_MODULE(example, m) {\n  py::class_<Pet, std::shared_ptr<Pet>>(m, \"Pet\").def(\"bark\", &Pet::bark);\n}\n")
    assert ("py:example.Pet.bark", "bark", "Pet") in _facts(src, "src/ext.cpp")
    assert ("py:example.Pet", "Pet", None) in _facts(src, "src/ext.cpp")


@pytest.mark.asyncio
@pytest.mark.parametrize("py", [b"import numpy\n\ndef run(x):\n    return numpy.linalg.norm(x)\n",
                                b"from numpy import linalg\n\ndef run(x):\n    return linalg.norm(x)\n",
                                b"import numpy.linalg as la\n\ndef run(x):\n    return la.norm(x)\n"])
async def test_a_library_submodule_is_not_the_repos_extension_of_its_name(graph, index_file, py) -> None:
    await index_file("cpp", "src/ext.cpp", _ext(b"PYBIND11_MODULE(linalg, m) {\n  m.def(\"norm\", &norm);\n}\n"), "cpp")
    await index_file("py", "pkg/run.py", py, "python")
    await _build(graph)
    assert _binding_calls(graph) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("py", [b"from torch import _C\n\ndef run():\n    return _C.add(1, 2)\n",
                                b"import torch._C as C\n\ndef run():\n    return C.add(1, 2)\n",
                                b"from torch._C import add\n\ndef run():\n    return add(1, 2)\n",
                                b"import torch._C\n\ndef run():\n    return torch._C.add(1, 2)\n"])
async def test_a_third_party_packages_extension_is_not_the_repos(graph, index_file, py) -> None:
    await index_file("cpp", "src/ext.cpp", _ext(b"PYBIND11_MODULE(_C, m) {\n  m.def(\"add\", &add);\n}\n"), "cpp")
    await index_file("py", "pkg/run.py", py, "python")
    await _build(graph)
    assert _binding_calls(graph) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("py", [b"from torch import _C\n\ndef run():\n    return _C.add(1, 2)\n",
                                b"import torch._C as C\n\ndef run():\n    return C.add(1, 2)\n",
                                b"from torch._C import add\n\ndef run():\n    return add(1, 2)\n"])
async def test_the_repos_own_package_reaches_its_extension(graph, index_file, py) -> None:
    await index_file("cpp", "src/ext.cpp", _ext(b"PYBIND11_MODULE(_C, m) {\n  m.def(\"add\", &add);\n}\n"), "cpp")
    await index_file("pkg", "torch/utils.py", b"def helper():\n    return 1\n", "python")
    await index_file("py", "app/run.py", py, "python")
    await _build(graph)
    assert _binding_calls(graph) == {("function:run", "function:add", "py:_C.add")}


@pytest.mark.asyncio
async def test_an_annotation_with_arguments_before_native(graph, index_file) -> None:
    java = b"package com.example;\nclass Calc {\n  @SuppressWarnings(\"unused\")\n  private static native int add(int a, int b);\n}\n"
    await index_file("j", "src/Calc.java", java, "java")
    await index_file("c", "jni/calc.c", C, "c")
    await _build(graph)
    assert _binds(graph) == {("function:Java_com_example_Calc_add", "method:Calc.add")}


def test_a_non_bmp_escape_is_one_character_and_a_lone_half_no_key() -> None:
    assert jni_demangle("Java_p_C_f_0d83d_0de00") == "p.C.f\U0001f600"
    assert jni_demangle("Java_p_C_f_0d83d") is None


@pytest.mark.asyncio
async def test_registration_removed_drops_an_untouched_callers_edge(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", _ext(b"PYBIND11_MODULE(example, m) {\n  m.def(\"add\", &add);\n}\n"), "cpp")
    await index_file("py", "pkg/run.py", RUN, "python")
    await _build(graph)
    assert _binding_calls(graph)
    graph.changed_names.clear()
    await index_file("cpp", "src/ext.cpp", _ext(b"PYBIND11_MODULE(example, m) {\n}\n"), "cpp")
    await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                 touched_record_ids={"cpp"}, facts_source=graph)
    assert _binding_calls(graph) == set()


@pytest.mark.asyncio
async def test_c_provider_removed_drops_binds(graph, index_file) -> None:
    await index_file("j", "src/Calc.java", b"package com.example;\nclass Calc {\n  native int add(int a, int b);\n}\n", "java")
    await index_file("c", "jni/calc.c", C, "c")
    await _build(graph)
    assert _binds(graph)
    graph.changed_names.clear()
    await index_file("c", "jni/calc.c", b"int other(void) { return 0; }\n", "c")
    await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                 touched_record_ids={"c"}, facts_source=graph)
    assert _binds(graph) == set()


@pytest.mark.asyncio
async def test_stub_removed_drops_binds_owned_by_an_untouched_impl(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", _ext(b"PYBIND11_MODULE(example, m) {\n  m.def(\"add\", &add);\n}\n"), "cpp")
    await index_file("pyi", "example.pyi", b"def add(a: int, b: int) -> int: ...\n", "python")
    await _build(graph)
    assert _binds(graph)
    graph.changed_names.clear()
    await index_file("pyi", "example.pyi", b"def other() -> None: ...\n", "python")
    await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                 touched_record_ids={"pyi"}, facts_source=graph)
    assert _binds(graph) == set()


@pytest.mark.asyncio
async def test_split_layout_impl_binds_the_stub_its_python_callers_call(graph, index_file) -> None:
    """bind.cpp registers, impl.cpp defines, example.pyi declares: impl.cpp#add BINDS the stub, and the Python call
    resolves to the stub (impact on impl.cpp#add steps through it: test_binding_tools)."""
    await index_file("h", "src/impl.hpp", b"int add(int a, int b);\n", "cpp")
    await index_file("impl", "src/impl.cpp", b"#include \"impl.hpp\"\nint add(int a, int b) { return a + b; }\n", "cpp")
    await index_file("cpp", "src/bind.cpp", b"#include <pybind11/pybind11.h>\n#include \"impl.hpp\"\n"
                                            b"PYBIND11_MODULE(example, m) {\n  m.def(\"add\", &add);\n}\n", "cpp")
    await index_file("pyi", "example.pyi", b"def add(a: int, b: int) -> int: ...\n", "python")
    await index_file("py", "pkg/run.py", RUN, "python")
    await _build(graph)
    files = graph.code_files

    def path(end: str) -> str:
        return files[graph.blocks[end.split("/", 1)[1]]["recordId"]]

    assert {(path(e["_from"]), path(e["_to"])) for e in graph.code_edges("BINDS")} == {("src/impl.cpp", "example.pyi")}
    assert ("pkg/run.py", "example.pyi") in {(path(e["_from"]), path(e["_to"])) for e in graph.code_edges("CALLS")}


FASTMATH = b"double clamp(double v) { return v; }\nPYBIND11_MODULE(_fastmath, m) {\n  m.def(\"clamp\", &clamp);\n}\n"
MODULE_FORMS = [b"from geom import _fastmath\n\ndef f(v):\n    return _fastmath.clamp(v)\n",
                b"from geom import _fastmath as fm\n\ndef f(v):\n    return fm.clamp(v)\n",
                b"from . import _fastmath\n\ndef f(v):\n    return _fastmath.clamp(v)\n",
                b"import geom._fastmath\n\ndef f(v):\n    return geom._fastmath.clamp(v)\n"]


@pytest.mark.asyncio
@pytest.mark.parametrize("py", MODULE_FORMS, ids=["from-pkg", "from-pkg-alias", "from-dot", "import-dotted"])
async def test_a_module_object_of_a_repo_package_reaches_its_extension(graph, index_file, py) -> None:
    """QA issue 1: the package has an `__init__.py`, so the import resolves into the repo and the call was counted
    unresolved, never reaching the binding hook."""
    await index_file("init", "geom/__init__.py", b"", "python")
    await index_file("cpp", "src/fastmath.cpp", FASTMATH, "cpp")
    await index_file("py", "geom/util.py", py, "python")
    result = await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph)
    assert _binding_calls(graph) == {("function:f", "function:clamp", "py:_fastmath.clamp")}
    assert result.unresolved == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("py", [MODULE_FORMS[0], MODULE_FORMS[3]], ids=["from-pkg", "import-dotted"])
async def test_a_module_object_of_a_library_package_is_not_the_repos_extension(graph, index_file, py) -> None:
    await index_file("cpp", "src/fastmath.cpp", FASTMATH, "cpp")
    await index_file("py", "app/util.py", py, "python")
    await _build(graph)
    assert _binding_calls(graph) == set()


@pytest.mark.asyncio
async def test_a_value_the_package_defines_is_no_extension_module(graph, index_file) -> None:
    await index_file("init", "geom/__init__.py", b"class _Fast:\n    def clamp(self, v):\n        return v\n\n_fastmath = _Fast()\n",
                     "python")
    await index_file("cpp", "src/fastmath.cpp", FASTMATH, "cpp")
    await index_file("py", "geom/util.py", MODULE_FORMS[0], "python")
    await _build(graph)
    assert _binding_calls(graph) == set()


def test_a_long_run_of_name_characters_is_read_in_one_pass() -> None:
    """Review: `_DEF`, `_SUB` and `_CLASS` tried every start inside a run of word characters (16,000 took seconds,
    holding the GIL). Anchored, a far longer run is one pass."""
    import time

    run = "A" * 200_000
    src = f"int add(int a) {{ return a; }}\nPYBIND11_MODULE(example, m) {{\n  {run};\n  py::class_<{run} x;\n"
    src += '  m.def("add", &add);\n}\n'
    started = time.perf_counter()
    assert ("py:example.add", "add", None) in _facts(src.encode(), "src/ext.cpp")
    assert time.perf_counter() - started < 5      # quadratic, this run took minutes


def test_a_registration_is_its_own_modules_only() -> None:
    src = (b"int f(int a) { return a; }\nint g(int a) { return a; }\n"
           b"PYBIND11_MODULE(_a, m) {\n  m.def(\"f\", &f);\n}\nPYBIND11_MODULE(_b, m) {\n  m.def(\"g\", &g);\n}\n")
    assert {k for k, _n, _q in _facts(src, "src/ext.cpp")} == {"py:_a.f", "py:_b.g"}


def test_an_unqualified_target_marks_the_free_function_not_a_method_of_its_name() -> None:
    src = (b"int add(int a) { return a; }\nstruct Other { int add(int a) { return a; } };\n"
           b"PYBIND11_MODULE(example, m) {\n  m.def(\"add\", &add);\n}\n")
    words = _words(src, "src/ext.cpp")
    assert words["function:add"] == ["binds:py:example.add"] and "method:Other.add" not in words


JAVA_CALC = b"package com.example;\nclass Calc {\n  native int add(int a, int b);\n}\n"


async def _two_providers(graph, index_file) -> None:
    await index_file("j", "src/Calc.java", JAVA_CALC, "java")
    await index_file("c1", "jni/calc.c", C, "c")
    await index_file("c2", "jni/calc2.c", C, "c")
    await _build(graph)
    assert _binds(graph) == set()      # two providers: ambiguous, no edge


async def _matches_a_full_build(graph, **incremental) -> set:
    await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph,
                                 **incremental)
    got = _binds(graph)
    await _build(graph)
    assert _binds(graph) == got
    return got


@pytest.mark.asyncio
async def test_a_provider_emptied_reselects_the_surviving_one(graph, index_file) -> None:
    """Review: dropping a file's blocks remembers its binding keys, so the declaration's other end is re-resolved."""
    from app.modules.code_graph.block_projection import drop_code_file_blocks

    await _two_providers(graph, index_file)
    graph.changed_names.clear()
    await drop_code_file_blocks(graph, "c2")
    assert "=bind:jni:com.example.Calc.add" in graph.changed_names["c2"]["changedNames"]
    assert await _matches_a_full_build(graph, touched_record_ids={"c2"}) == {
        ("function:Java_com_example_Calc_add", "method:Calc.add")}


@pytest.mark.asyncio
async def test_a_provider_deleted_reselects_the_surviving_one(graph, index_file) -> None:
    from app.modules.code_graph import deleted_files

    await _two_providers(graph, index_file)
    names = await deleted_files.defined_names(graph, ORG_ID, "c2")
    assert "=bind:jni:com.example.Calc.add" in names
    await graph.delete_blocks_for_records(["c2"])
    graph.code_files.pop("c2")
    graph.blobs.pop("c2", None)
    assert await _matches_a_full_build(graph, touched_record_ids=set(), deleted_names=names) == {
        ("function:Java_com_example_Calc_add", "method:Calc.add")}


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"def f(_fastmath: IOBase):\n    return _fastmath.clamp(1)\n",
                                  b"def f():\n    _fastmath = open('x')\n    return _fastmath.clamp(1)\n"],
                         ids=["typed-parameter", "assigned-local"])
async def test_a_local_that_shadows_the_imported_module_is_no_extension_call(graph, index_file, body) -> None:
    await index_file("init", "geom/__init__.py", b"", "python")
    await index_file("cpp", "src/fastmath.cpp", FASTMATH, "cpp")
    await index_file("py", "geom/util.py", b"from geom import _fastmath\n\n" + body, "python")
    await _build(graph)
    assert _binding_calls(graph) == set()


# --- CodeRabbit round 3 ----------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_commented_out_package_is_not_the_package(graph, index_file) -> None:
    java = b"/*\npackage wrong;\n*/\n// package wrong2;\npackage com.example;\nclass Calc {\n  native int add(int a, int b);\n}\n"
    await index_file("j", "src/Calc.java", java, "java")
    await index_file("c", "jni/calc.c", C, "c")
    await _build(graph)
    assert _binds(graph) == {("function:Java_com_example_Calc_add", "method:Calc.add")}


def test_a_lambda_in_a_class_chain_ends_no_registration() -> None:
    src = (b"struct Pet { int name; void bark() {} };\nPYBIND11_MODULE(example, m) {\n"
           b"  py::class_<Pet>(m, \"Pet\")\n    .def(\"name\", [](Pet &p) { return p.name; })\n"
           b"    .def(\"bark\", &Pet::bark);\n  m.def(\"other\", &other);\n}\n")
    assert _facts(src, "src/ext.cpp") == {("py:example.Pet", "Pet", None), ("py:example.Pet.bark", "bark", "Pet"),
                                          ("py:example.other", "other", None)}


def test_a_module_def_inside_a_class_chain_lambda_stays_the_modules() -> None:
    src = (b"struct Pet { void bark() {} };\nPYBIND11_MODULE(example, m) {\n"
           b"  py::class_<Pet>(m, \"Pet\")\n    .def(\"setup\", [m](Pet &) mutable {\n"
           b"      int unused = 0;\n      m.def(\"other\", &other);\n    })\n"
           b"    .def(\"bark\", &Pet::bark);\n}\n")
    assert _facts(src, "src/ext.cpp") == {("py:example.Pet", "Pet", None), ("py:example.Pet.bark", "bark", "Pet"),
                                          ("py:example.other", "other", None)}


def test_a_long_class_chain_is_scanned_in_one_pass() -> None:
    import time

    from app.modules.parsers.code_parser.bindings import _pybind
    from app.modules.parsers.code_parser.models import ParsedFile
    # The full parser is too slow on a file this size to time the chain scan alone.
    defs = "".join(f'\n    .def("m{i}", &Pet::m{i}, "{"x" * 300}")' for i in range(6000))
    parsed = ParsedFile(language="cpp")
    started = time.perf_counter()
    _pybind(parsed, f"PYBIND11_MODULE(example, m) {{\n  py::class_<Pet>(m, \"Pet\"){defs};\n}}\n".encode())
    assert time.perf_counter() - started < 6      # quadratic, recounting the chain prefix per `.def` took about 12 s
    assert len(parsed.pending) == 6001 and parsed.pending[-1].context == "py:example.Pet.m5999"


@pytest.mark.asyncio
async def test_a_submodules_stub_is_bound_to_its_registration(graph, index_file) -> None:
    from .test_bindings_pybind import EXT
    await index_file("cpp", "src/ext.cpp", EXT, "cpp")
    await index_file("pyi", "example/sub.pyi", b"def mul(a: int, b: int) -> int: ...\n", "python")
    await _build(graph)
    assert _binds(graph) == {("function:mul", "function:mul")}
