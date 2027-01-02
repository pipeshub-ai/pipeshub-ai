"""CG13: a Python call into a pybind11/nanobind module the repo builds reaches the C++ implementation (binding CALLS),
and a `.pyi` stub of it is BOUND to that implementation (BINDS). Always INFERRED."""
import pytest

from app.modules.code_graph.edge_builder import build_code_graph_edges
from app.modules.parsers.code_parser.code_file_parser import CodeFileParser

from .conftest import GROUP_ID, ORG_ID
from .test_import_binding import _build

pytestmark = pytest.mark.asyncio

EXT = (b"#include <pybind11/pybind11.h>\nnamespace py = pybind11;\nint add(int a, int b) { return a + b; }\n"
       b"int mul(int a, int b) { return a * b; }\nstruct Pet { void bark() {} };\n"
       b"PYBIND11_MODULE(example, m) {\n  m.def(\"add\", &add, \"doc\");\n"
       b"  py::class_<Pet>(m, \"Pet\").def(py::init<>()).def(\"bark\", &Pet::bark);\n"
       b"  auto sub = m.def_submodule(\"sub\");\n  sub.def(\"mul\", &mul);\n}\n")


def _qname(graph, end: str) -> str:
    return graph.blocks[end.split("/", 1)[1]]["qualifiedName"]


def _binding_calls(graph) -> set[tuple[str, str, str]]:
    return {(_qname(graph, e["_from"]), _qname(graph, e["_to"]), e.get("context"))
            for e in graph.code_edges("CALLS") if e.get("resolution") == "binding"}


def _binds(graph) -> set[tuple[str, str]]:
    return {(_qname(graph, e["_from"]), _qname(graph, e["_to"])) for e in graph.code_edges("BINDS")}


async def _py(index_file, source: bytes, path: str = "pkg/run.py", record: str = "py") -> None:
    await index_file(record, path, source, "python")


async def test_a_python_call_into_the_module_reaches_the_cpp_function_inferred(graph, index_file) -> None:
    """The planner's repro (test_cg13_binding_gaps.py::test_pybind11_def_is_not_linked_to_python_callers), flipped."""
    await index_file("cpp", "src/ext.cpp", EXT, "cpp")
    await _py(index_file, b"import example\n\ndef run():\n    return example.add(1, 2)\n")
    await _build(graph)
    assert _binding_calls(graph) == {("function:run", "function:add", "py:example.add")}
    edge, = [e for e in graph.code_edges("CALLS") if e.get("resolution") == "binding"]
    assert (edge["confidence"], edge["binding"], edge["line"]) == ("INFERRED", "py", 4)
    # A call the repo builds the target of is no library call: it is not listed in the block's externalRefs.
    assert [r for b in graph.blocks.values() for r in b.get("externalRefs") or ()] == []


async def test_import_alias_from_import_class_and_submodule(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", EXT, "cpp")
    await _py(index_file, b"import example as ex\nfrom example import sub\nfrom example import add\n\n"
                          b"def run():\n    ex.Pet()\n    sub.mul(1, 2)\n    return add(1, 2)\n")
    await _build(graph)
    assert _binding_calls(graph) == {("function:run", "struct:Pet", "py:example.Pet"),
                                     ("function:run", "function:mul", "py:example.sub.mul"),
                                     ("function:run", "function:add", "py:example.add")}


async def test_nanobind_module_is_read_too(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", b"#include <nanobind/nanobind.h>\nint add(int a, int b) { return a + b; }\n"
                                           b"NB_MODULE(example, m) {\n  m.def(\"add\", &add);\n}\n", "cpp")
    await _py(index_file, b"import example\n\ndef run():\n    return example.add(1, 2)\n")
    await _build(graph)
    assert _binding_calls(graph) == {("function:run", "function:add", "py:example.add")}


async def test_unrelated_module_unregistered_name_and_method_as_function_give_no_edge(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", EXT, "cpp")
    await _py(index_file, b"import numpy\nimport example\n\ndef run():\n    numpy.add(1, 2)\n"
                          b"    example.bark()\n    return example.mul(1, 2)\n")
    await _build(graph)
    assert _binding_calls(graph) == set()


async def test_two_modules_of_one_name_in_different_files_give_no_edge(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", EXT, "cpp")
    await index_file("cpp2", "other/ext.cpp", EXT, "cpp")
    await _py(index_file, b"import example\n\ndef run():\n    return example.add(1, 2)\n")
    await _build(graph)
    assert _binding_calls(graph) == set()


async def test_registration_in_one_file_target_in_another(graph, index_file) -> None:
    await index_file("h", "src/impl.hpp", b"int add(int a, int b);\n", "cpp")
    await index_file("impl", "src/impl.cpp", b"#include \"impl.hpp\"\nint add(int a, int b) { return a + b; }\n", "cpp")
    await index_file("cpp", "src/bind.cpp", b"#include <pybind11/pybind11.h>\n#include \"impl.hpp\"\n"
                                            b"PYBIND11_MODULE(example, m) {\n  m.def(\"add\", &add);\n}\n", "cpp")
    await _py(index_file, b"import example\n\ndef run():\n    return example.add(1, 2)\n")
    await _build(graph)
    calls = [e for e in graph.code_edges("CALLS") if e.get("resolution") == "binding"]
    assert [graph.code_files[graph.blocks[e["_to"].split("/", 1)[1]]["recordId"]] for e in calls] == ["src/impl.cpp"]


async def test_a_pyi_stub_is_bound_to_the_implementation(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", EXT, "cpp")
    await index_file("pyi", "example.pyi", b"def add(a: int, b: int) -> int: ...\nclass Pet:\n    def bark(self) -> None: ...\n",
                     "python")
    await _build(graph)
    assert _binds(graph) == {("function:add", "function:add"), ("struct:Pet", "class:Pet"),
                             ("method:Pet.bark", "method:Pet.bark")}
    assert {graph.code_files[graph.blocks[e["_from"].split("/", 1)[1]]["recordId"]] for e in graph.code_edges("BINDS")} \
        == {"src/ext.cpp"}  # implementation -> declaration
    assert {(e["confidence"], e["binding"]) for e in graph.code_edges("BINDS")} == {("INFERRED", "py")}


async def test_two_stubs_of_one_module_in_different_files_bind_neither(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", EXT, "cpp")
    await index_file("pyi", "a/example.pyi", b"def add(a: int, b: int) -> int: ...\n", "python")
    await index_file("pyi2", "b/example.pyi", b"def add(a: int, b: int) -> int: ...\n", "python")
    await _build(graph)
    assert _binds(graph) == set()


async def _incremental(graph, index_file, record_id, path, source, language) -> tuple[set, set]:
    graph.changed_names.clear()
    await index_file(record_id, path, source, language)
    await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                 touched_record_ids={record_id}, facts_source=graph)
    incremental = (_binds(graph), _binding_calls(graph))
    await _build(graph)
    assert (_binds(graph), _binding_calls(graph)) == incremental  # what a full build writes
    return incremental


async def test_incremental_registration_added_reaches_an_untouched_caller(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", b"int add(int a, int b) { return a + b; }\n", "cpp")
    await _py(index_file, b"import example\n\ndef run():\n    return example.add(1, 2)\n")
    await _build(graph)
    assert _binding_calls(graph) == set()
    _binds_now, calls = await _incremental(graph, index_file, "cpp", "src/ext.cpp", EXT, "cpp")
    assert calls == {("function:run", "function:add", "py:example.add")}


async def test_incremental_registration_renamed_drops_the_callers_edge(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", EXT, "cpp")
    await _py(index_file, b"import example\n\ndef run():\n    return example.add(1, 2)\n")
    await _build(graph)
    assert _binding_calls(graph)
    renamed = EXT.replace(b'm.def("add"', b'm.def("plus"')
    _binds_now, calls = await _incremental(graph, index_file, "cpp", "src/ext.cpp", renamed, "cpp")
    assert calls == set()


async def test_incremental_registration_retargeted_moves_the_binds_owned_by_another_file(graph, index_file) -> None:
    """The BINDS edge is the implementation's file's: a registration edited in bind.cpp re-resolves impl files."""
    await index_file("h", "src/impl.hpp", b"int add(int a, int b);\nint add2(int a, int b);\n", "cpp")
    await index_file("impl", "src/impl.cpp", b"#include \"impl.hpp\"\nint add(int a, int b) { return a + b; }\n", "cpp")
    await index_file("impl2", "src/impl2.cpp", b"#include \"impl.hpp\"\nint add2(int a, int b) { return a; }\n", "cpp")
    bind = b"#include <pybind11/pybind11.h>\n#include \"impl.hpp\"\nPYBIND11_MODULE(example, m) {\n  m.def(\"add\", &add);\n}\n"
    await index_file("cpp", "src/bind.cpp", bind, "cpp")
    await index_file("pyi", "example.pyi", b"def add(a: int, b: int) -> int: ...\n", "python")
    await _build(graph)
    assert _binds(graph) == {("function:add", "function:add")}
    binds, _calls = await _incremental(graph, index_file, "cpp", "src/bind.cpp", bind.replace(b"&add", b"&add2"), "cpp")
    assert binds == {("function:add2", "function:add")}


async def test_incremental_stub_added_binds_an_implementation_in_an_untouched_file(graph, index_file) -> None:
    await index_file("cpp", "src/ext.cpp", EXT, "cpp")
    await index_file("pyi", "example.pyi", b"def other() -> None: ...\n", "python")
    await _build(graph)
    assert _binds(graph) == set()
    binds, _calls = await _incremental(graph, index_file, "pyi", "example.pyi",
                                       b"def other() -> None: ...\ndef add(a: int, b: int) -> int: ...\n", "python")
    assert binds == {("function:add", "function:add")}


def _words(source: bytes, path: str) -> dict[str, list[str]]:
    container = CodeFileParser().parse_to_blocks(source, path.rsplit("/", 1)[-1], path)
    return {b.code_metadata.qualified_name: b.code_metadata.modifiers
            for b in (*container.block_groups, *container.blocks) if b.code_metadata and b.code_metadata.modifiers}


def _facts(source: bytes, path: str) -> set[tuple[str, str, str | None]]:
    container = CodeFileParser().parse_to_blocks(source, path.rsplit("/", 1)[-1], path)
    return {(f["context"], f["toName"], f.get("qualifiedPrefix")) for b in (*container.block_groups, *container.blocks)
            if b.code_metadata for f in b.code_metadata.pending_edges or () if f["relation"] == "BINDS"}


async def test_registrations_key_functions_methods_under_their_class_and_submodules() -> None:
    assert _facts(EXT, "src/ext.cpp") == {("py:example.add", "add", None), ("py:example.Pet", "Pet", None),
                                          ("py:example.Pet.bark", "bark", "Pet"), ("py:example.sub.mul", "mul", None)}
    words = _words(EXT, "src/ext.cpp")
    assert words["function:add"] == ["binds:py:example.add"] and words["method:Pet.bark"] == ["binds:py:example.Pet.bark"]


async def test_stub_keys_use_the_module_name_of_the_file() -> None:
    assert _words(b"def add(a, b): ...\ndef _private(): ...\n", "pkg/_core.pyi") == {
        "function:add": ["bound:py:_core.add", "bound:py:pkg._core.add"]}
    assert _words(b"def add(a, b): ...\n", "pkg/example/__init__.pyi") == {
        "function:add": ["bound:py:example.add", "bound:py:pkg.example.add"]}
    assert _words(b"def add(a, b): ...\n", "pkg/example.py") == {}


SPLIT_RUN = b"import example\n\ndef run():\n    return example.add(1, 2)\n"


async def test_incremental_registration_retargeted_to_another_class_moves_the_callers_edge(graph, index_file) -> None:
    """Review: `&A::f` to `&B::f` keeps the target name `f`; the qualifier is part of what changed."""
    await index_file("a", "src/a.cpp", b"struct A { static int f(int x) { return x; } };\n", "cpp")
    await index_file("b", "src/b.cpp", b"struct B { static int f(int x) { return x; } };\n", "cpp")
    bind = b"#include <pybind11/pybind11.h>\nPYBIND11_MODULE(example, m) {\n  m.def(\"add\", &A::f);\n}\n"
    await index_file("cpp", "src/bind.cpp", bind, "cpp")
    await _py(index_file, SPLIT_RUN)
    await _build(graph)
    assert _binding_calls(graph) == {("function:run", "method:A.f", "py:example.add")}
    _binds_now, calls = await _incremental(graph, index_file, "cpp", "src/bind.cpp", bind.replace(b"&A::f", b"&B::f"), "cpp")
    assert calls == {("function:run", "method:B.f", "py:example.add")}


async def test_incremental_target_defined_in_a_new_file_reaches_an_untouched_caller(graph, index_file) -> None:
    """Review: bind.cpp registers `&f` as `add`, no `.pyi`; the implementation arrives in a new file."""
    await index_file("h", "src/impl.hpp", b"int f(int a);\n", "cpp")
    await index_file("cpp", "src/bind.cpp", b"#include <pybind11/pybind11.h>\n#include \"impl.hpp\"\n"
                                            b"PYBIND11_MODULE(example, m) {\n  m.def(\"add\", &f);\n}\n", "cpp")
    await _py(index_file, SPLIT_RUN)
    await _build(graph)
    before = _binding_calls(graph)
    _binds_now, calls = await _incremental(graph, index_file, "impl", "src/impl.cpp",
                                           b"#include \"impl.hpp\"\nint f(int a) { return a; }\n", "cpp")
    assert calls == {("function:run", "function:f", "py:example.add")} != before


async def test_literal_contents_neither_close_the_module_nor_register() -> None:
    """Review: a `}` in a docstring closes no module body; a registration in a raw string or char literal is text."""
    src = (b"#include <pybind11/pybind11.h>\nint add(int a, int b) { return a + b; }\n"
           b"PYBIND11_MODULE(example, m) {\n  m.doc() = \"}\";\n  char c = '}';\n"
           b"  m.attr(\"doc2\") = R\"doc(m.def(\"fake\", &add); })doc\";\n  m.def(\"add\", &add);\n}\n")
    assert _facts(src, "src/ext.cpp") == {("py:example.add", "add", None)}
