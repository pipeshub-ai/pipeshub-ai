"""CG13: BINDS from a JNI C/C++ implementation to its Java `native` declaration, full and incremental."""
import pytest

from app.agents.actions.code_graph.neighbours import IMPACT_RELATIONS
from app.agents.actions.code_graph.ops import CROSS_FILE_RELATIONS, HERITAGE_RELATIONS
from app.modules.code_graph.edge_builder import build_code_graph_edges
from app.modules.parsers.code_parser.bindings import jni_demangle

from .conftest import GROUP_ID, ORG_ID
from .test_import_binding import _build

JAVA = b"package com.example;\nclass Calc {\n  native int add(int a, int b);\n  int twice(int x) { return add(x, x); }\n}\n"
C = (b"#include <jni.h>\nJNIEXPORT jint JNICALL Java_com_example_Calc_add(JNIEnv *env, jobject self, jint a, jint b)"
     b" { return a + b; }\n")


def _binds(graph) -> set[tuple[str, str]]:
    def q(end: str) -> str:
        return graph.blocks[end.split("/", 1)[1]]["qualifiedName"]
    return {(q(e["_from"]), q(e["_to"])) for e in graph.code_edges("BINDS")}


def _docs(graph) -> list[dict]:
    return list(graph.code_edges("BINDS"))


@pytest.mark.parametrize("name,key", [
    ("Java_com_example_Calc_add", "com.example.Calc.add"),
    ("Java_com_example_Calc_add__II", "com.example.Calc.add"),
    ("Java_com_ex_1ample_My_1Cls_f", "com.ex_ample.My_Cls.f"),
    ("Java_com_example_Calc_00024Inner_f", "com.example.Calc$Inner.f"),
    ("Java_com_example_Calc_add__Ljava_lang_String_2", "com.example.Calc.add"),
    ("Javax_foo", None), ("Java_", None),
])
def test_jni_demangle(name, key) -> None:
    assert jni_demangle(name) == key


@pytest.mark.asyncio
async def test_c_impl_binds_java_native_inferred(graph, index_file) -> None:
    await index_file("j", "src/com/example/Calc.java", JAVA, "java")
    await index_file("c", "jni/calc.c", C, "c")
    await _build(graph)
    assert _binds(graph) == {("function:Java_com_example_Calc_add", "method:Calc.add")}
    doc, = _docs(graph)
    assert graph.code_files[graph.blocks[doc["_from"].split("/", 1)[1]]["recordId"]] == "jni/calc.c"  # impl -> declaration
    assert (doc["confidence"], doc["resolution"], doc.get("context")) == ("INFERRED", "binding", "jni:com.example.Calc.add")


@pytest.mark.asyncio
async def test_overloaded_natives_all_bind_from_short_and_long_names(graph, index_file) -> None:
    java = (b"package com.example;\nclass Calc {\n  native int add(int a, int b);\n  native long add(long a, long b);\n}\n")
    await index_file("j", "src/Calc.java", java, "java")
    await index_file("c", "jni/calc.c", b"int Java_com_example_Calc_add__JJ(void *e, void *s, long a, long b) { return 0; }\n", "c")
    await _build(graph)
    targets = [e["_to"] for e in graph.code_edges("BINDS")]
    assert len(targets) == 2 and len(set(targets)) == 2  # both overloads, as JNI cannot tell them apart by the short key


@pytest.mark.asyncio
async def test_nested_class_and_escaped_underscore(graph, index_file) -> None:
    java = b"package com.ex_ample;\nclass Outer {\n  static class My_Cls { native void f(); }\n}\n"
    await index_file("j", "src/Outer.java", java, "java")
    await index_file("c", "jni/o.c", b"void Java_com_ex_1ample_Outer_00024My_1Cls_f(void *e, void *s) {}\n", "c")
    await _build(graph)
    assert len(_binds(graph)) == 1


@pytest.mark.asyncio
async def test_no_link_without_native_or_wrong_package(graph, index_file) -> None:
    await index_file("j", "src/Calc.java", b"package com.example;\nclass Calc {\n  int add(int a, int b) { return 0; }\n}\n", "java")
    await index_file("j2", "src/Other.java", b"package org.other;\nclass Calc {\n  native int add(int a, int b);\n}\n", "java")
    await index_file("c", "jni/calc.c", C, "c")
    await _build(graph)
    assert _binds(graph) == set()


@pytest.mark.asyncio
async def test_two_c_providers_in_different_files_give_no_edge(graph, index_file) -> None:
    await index_file("j", "src/Calc.java", JAVA, "java")
    await index_file("c", "jni/calc.c", C, "c")
    await index_file("c2", "jni/calc_v2.c", C, "c")
    await _build(graph)
    assert _binds(graph) == set()


@pytest.mark.asyncio
async def test_static_or_prototype_c_function_is_never_a_provider(graph, index_file) -> None:
    await index_file("j", "src/Calc.java", JAVA, "java")
    await index_file("c", "jni/calc.c", b"static int Java_com_example_Calc_add(void *e, void *s, int a, int b) { return 0; }\n", "c")
    await index_file("h", "jni/calc.h", b"int Java_com_example_Calc_add(void *e, void *s, int a, int b);\n", "c")
    await _build(graph)
    assert _binds(graph) == set()


async def _incremental(graph, index_file, record_id, path, source, language) -> set:
    graph.changed_names.clear()
    await index_file(record_id, path, source, language)
    await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                 touched_record_ids={record_id}, facts_source=graph)
    incremental = _binds(graph)
    await _build(graph)
    assert _binds(graph) == incremental  # what a full build writes
    return incremental


@pytest.mark.asyncio
async def test_incremental_native_added_on_java_side_only(graph, index_file) -> None:
    await index_file("j", "src/Calc.java", b"package com.example;\nclass Calc {\n  int add(int a, int b) { return 0; }\n}\n", "java")
    await index_file("c", "jni/calc.c", C, "c")
    await _build(graph)
    assert _binds(graph) == set()
    assert await _incremental(graph, index_file, "j", "src/Calc.java", JAVA, "java") == {
        ("function:Java_com_example_Calc_add", "method:Calc.add")}


@pytest.mark.asyncio
async def test_incremental_native_removed_on_java_side_only(graph, index_file) -> None:
    await index_file("j", "src/Calc.java", JAVA, "java")
    await index_file("c", "jni/calc.c", C, "c")
    await _build(graph)
    assert len(_binds(graph)) == 1
    plain = b"package com.example;\nclass Calc {\n  int add(int a, int b) { return 0; }\n}\n"
    assert await _incremental(graph, index_file, "j", "src/Calc.java", plain, "java") == set()


@pytest.mark.asyncio
async def test_incremental_provider_added_on_c_side_only(graph, index_file) -> None:
    await index_file("j", "src/Calc.java", JAVA, "java")
    await index_file("c", "jni/calc.c", b"int other(void) { return 0; }\n", "c")
    await _build(graph)
    assert await _incremental(graph, index_file, "c", "jni/calc.c", C, "c") == {
        ("function:Java_com_example_Calc_add", "method:Calc.add")}


def test_binds_is_walked_by_tools_but_is_not_heritage() -> None:
    assert "BINDS" in CROSS_FILE_RELATIONS and "BINDS" in IMPACT_RELATIONS
    assert "BINDS" not in HERITAGE_RELATIONS


@pytest.mark.asyncio
async def test_an_unrelated_edit_writes_no_binding_edge_owned_by_a_file_not_re_resolved(graph, index_file) -> None:
    await index_file("j", "src/Calc.java", JAVA, "java")
    await index_file("c", "jni/calc.c", C, "c")
    await index_file("u", "src/Util.java", b"package com.example;\nclass Util { int one() { return 1; } }\n", "java")
    await _build(graph)
    graph.changed_names.clear()
    await index_file("u", "src/Util.java", b"package com.example;\nclass Util { int one() { return 2; } }\n", "java")
    result = await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                          touched_record_ids={"u"}, facts_source=graph)
    assert result.edges_by_type.get("BINDS", 0) == 0 and len(_binds(graph)) == 1
