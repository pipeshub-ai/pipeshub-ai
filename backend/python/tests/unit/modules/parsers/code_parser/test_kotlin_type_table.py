"""Kotlin parse facts for typed receivers: the type table (written types, `val b = Box()`, shadowing binders), the
callee without a prefix operator or null mark the grammar reads into it, and a delegating class's body that the
grammar reads as a trailing lambda."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.engine import _get_parser, parse_code
from app.modules.parsers.code_parser.lang_config import config_for_language
from app.modules.parsers.code_parser.languages import kotlin

CALLS = RecordRelations.CALLS.value


def _table(source: bytes, function: str | None = None) -> dict[str, str]:
    root = _get_parser(config_for_language("kotlin")).parse(source).root_node
    if function:
        stack = [root]
        while stack:
            node = stack.pop()
            name = node.child_by_field_name("name") or next(
                (c for c in node.named_children if c.type == "identifier"), None)
            if node.type == "function_declaration" and name is not None and name.text.decode() == function:
                root = node
                break
            stack.extend(node.named_children)
    table: dict[str, str] = {}
    kotlin.type_table(root, source, table, None)
    return table


def _calls(source: bytes) -> set[tuple]:
    return {(f.to_name, f.is_member_call, f.receiver, f.qualified_prefix) for f in parse_code(source, "kotlin").pending
            if f.relation == CALLS}


def test_each_binding_form_is_typed_by_its_written_type() -> None:
    source = (b"class H(private val box: Box, val name: String, n: Int) {\n  private val other: Box = Box()\n"
              b"  lateinit var late: Box\n  val inferred = Box()\n"
              b"  fun f(b: Box, xs: List<Box>, m: Map<String, Box>?, q: Box?) {\n"
              b"    val c: Box = make()\n    val d = Box()\n    var e: com.acme.Box? = null\n    val g = make()\n"
              b"    val lower = box()\n  }\n}\n")
    assert _table(source) == {"box": "Box", "name": "String", "n": "Int", "other": "Box", "late": "Box", "inferred": "Box",
                              "b": "Box", "xs": "List", "m": "Map", "q": "Box", "c": "Box", "d": "Box"}


def test_a_package_qualified_type_is_not_typed_by_its_bare_name() -> None:
    """`com.acme.other.Box` is no same-package `Box` (the table holds bare names); `Outer.Inner` keeps its last name,
    and its qualifier under QUALIFIED (QA I1); a name written several ways keeps "" there."""
    source = b"fun f(a: com.acme.other.Box, b: Outer.Inner, c: com.acme.other.Box?) {}\n"
    assert _table(source) == {"b": "Inner", f"{kotlin.QUALIFIED}Inner": "Outer"}
    assert _table(b"fun f(a: A.Inner, b: B.Inner, c: Box) {}\n") == {
        "a": "Inner", "b": "Inner", "c": "Box", f"{kotlin.QUALIFIED}Inner": ""}


def test_a_name_bound_to_two_types_or_once_untyped_is_dropped() -> None:
    source = (b"class H(val b: Box) {\n  fun f(xs: List<Other>) {\n    xs.forEach { b -> b.run() }\n"
              b"    for (c in xs) c.parseM()\n    try { } catch (e: Exception) { e.parseM() }\n    val (p, q) = pair\n  }\n"
              b"  fun g(c: Box, e: Box, p: Box, q: Box, two: Box) = 1\n  fun k(two: Other, fn: () -> Unit) = 1\n"
              b"  val fn: Box = Box()\n}\n")
    assert _table(source) == {"xs": "List"}


def test_a_function_s_own_table_types_its_names() -> None:
    source = b"class H {\n  fun fa(c: Box) { c.parseM() }\n  fun fb(c: Other) { xs.forEach { c -> c.x() } }\n}\n"
    assert _table(source, "fa") == {"c": "Box"}
    assert _table(source, "fb") == {}
    assert "c" not in _table(source)   # file-wide: two types


@pytest.mark.parametrize(("source", "want"), [
    (b"fun f() { if (!check()) return }", ("check", False, None, None)),
    (b"fun f(b: Box) = !b.ok()", ("ok", True, "b", "b")),
    (b"fun f() = !this.ok()", ("ok", True, "this", "this")),
    (b"fun f() { val a = -count(1) }", ("count", False, None, None)),
    (b"fun f() { val a = +x() }", ("x", False, None, None)),
    (b"fun f(n: Box?) { n?.parseM() }", ("parseM", True, "n", "n")),
    (b"fun f(n: Box?) { n!!.parseM() }", ("parseM", True, "n", "n")),
    (b"fun f() { a.b.c() }", ("c", True, "b", "a.b")),
], ids=["bang-bare", "bang-member", "bang-this", "minus", "plus", "safe-call", "not-null", "plain"])
def test_a_callee_drops_the_operators_the_grammar_reads_into_it(source: bytes, want: tuple) -> None:
    assert want in _calls(source)


DELEGATING = [
    b"class B(val d: R) : R by d {\n    override fun all() = 1\n}\n",
    b"class A3(private val d: R) : Base(), R by d {\n    override fun a3() = 1\n}\n",
    b"class A4(d: R) : R by d, S {\n    override fun a4() = 1\n}\n",
    b"class A5(d: R) : R by d\n{\n    override fun a5() = 1\n}\n",
    b"class A6 : R by Impl() {\n    override fun a6() = 1\n}\n",
    b"class A7(d: R) : R by d.inner {\n    fun a7() = 1\n}\n",
    b"class B1(d: R<T>) : R<T> by d {\n    override fun b1() = 1\n}\n",
    b"class B2(delegate: R) : R by delegate {\n    override fun b2() = 1\n}\n",
    b"class B5<T>(d: R) : R by d {\n    override fun b5() = 1\n}\n",
    b"class B7(source: R) : R by source {\n    fun b7() = 1\n}\n",
    b"class L(delegate: R) : R by delegate { override fun get(k: String): Int? = null }\n",
]


@pytest.mark.parametrize("source", DELEGATING, ids=lambda s: s.split(b"(")[0].split(b" ")[1].decode())
def test_a_delegating_class_keeps_its_body_and_its_heritage(source: bytes) -> None:
    parsed = parse_code(source, "kotlin")
    cls = next(s for s in parsed.symbols if s.kind == "class")
    assert [s.name for s in parsed.symbols if s.kind == "method" and s.parent_chain == (cls.name,)]
    assert "R" in {f.to_name for f in parsed.pending if f.relation == RecordRelations.IMPLEMENTS.value}
    assert not {f.to_name for f in parsed.pending if f.relation == CALLS} & {"d", "delegate", "source"}


def test_a_delegating_object_keeps_its_body() -> None:
    """`object O : R by d { ... }` has the class's grammar quirk: its methods are still its own."""
    parsed = parse_code(b"object O : R by d {\n  override fun get(): Int { return 1 }\n}\n", "kotlin")
    assert ("get", ("O",)) in {(s.name, s.parent_chain) for s in parsed.symbols if s.kind == "method"}


def _receiver_types(source: bytes) -> list[tuple[int, str | None]]:
    return [(f.line, f.receiver_type) for f in parse_code(source, "kotlin").pending
            if f.relation == CALLS and f.to_name == "parseM"]


def test_a_nested_function_s_parameter_never_types_its_enclosing_function() -> None:
    """`inner(b: Other)` types `b` in `inner` only; `outer`'s `b` (the class's `Box`, which the file table drops as
    written two ways) is left untyped rather than taking `Other` (review)."""
    source = (b"class H(val b: Box) {\n  fun outer() {\n    fun inner(b: Other) {\n      b.parseM()\n    }\n"
              b"    b.parseM()\n  }\n}\n")
    assert _receiver_types(source) == [(4, "Other"), (6, None)]


def test_a_catch_block_s_own_binding_stays_in_it() -> None:
    source = (b"fun f(b: Box) {\n  try { } catch (e: Exception) {\n    val b: Other = Other()\n    b.parseM()\n  }\n"
              b"  b.parseM()\n}\n")
    assert _receiver_types(source) == [(4, "Other"), (6, "Box")]


def test_a_nested_catch_block_inherits_the_outer_catch_s_binding() -> None:
    """The inner catch sees the outer catch's `b: Other`, never the function's `b: Box` it hides (review)."""
    source = (b"fun f(b: Box) {\n  try { } catch (e: Exception) {\n    val b: Other = Other()\n"
              b"    try { } catch (x: Exception) {\n      b.parseM()\n    }\n  }\n}\n")
    assert _receiver_types(source) == [(5, "Other")]


def test_an_import_keeps_the_imported_type_s_path() -> None:
    table = _table(b"package com.acme\n\nimport com.acme.Other as Config\nimport org.lib.Box\n\nclass A\n")
    assert table[f"{kotlin.IMPORTED}Config"] == "com.acme.Other"
    assert table[f"{kotlin.IMPORTED}Box"] == "org.lib.Box"
