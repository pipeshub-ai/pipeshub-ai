"""JVM package scope: a Java or Kotlin file sees its own package's types without an import (the package read from
the path, source roots dropped), which types Kotlin receivers and resolves same-package static and object calls.
A match in another module (the path before the last `src/`) is INFERRED; a Kotlin explicit import of another
package's type beats the package."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.engine import _collect_type_table_java, _get_parser
from app.modules.parsers.code_parser.lang_config import config_for_language
from app.modules.parsers.code_parser.languages import kotlin

from .test_import_binding import _build, _targets
from .test_ruby_calls import _confidence

CALLS = RecordRelations.CALLS.value
KT = "src/main/kotlin/com/acme"
BOX = b"package com.acme\n\nclass Box {\n    fun parseM(s: String): Int = s.length\n    fun ok(): Boolean = true\n}\n"


async def _repo(index_file, files: dict[str, bytes]) -> None:
    for i, (path, src) in enumerate(files.items()):
        lang = {"kt": "kotlin", "java": "java", "scala": "scala"}[path.rsplit(".", 1)[1]]
        await index_file(f"r{i}", path, src, lang)


@pytest.mark.asyncio
async def test_kotlin_typed_receivers_reach_their_package_s_type(graph, index_file) -> None:
    await _repo(index_file, {
        f"{KT}/Box.kt": BOX,
        f"{KT}/other/Box.kt": b"package com.acme.other\n\nclass Box {\n    fun parseM(s: String): Int = 0\n}\n",
        f"{KT}/Registry.kt": b"package com.acme\n\nobject Registry {\n    fun register(b: Box) {}\n}\n",
        f"{KT}/Use.kt": (b"package com.acme\n\nclass H(private val box: Box) {\n"
                         b"    fun p(b: Box): Int = b.parseM(\"x\")\n"
                         b"    fun l(): Int {\n        val b = Box()\n        return b.parseM(\"y\")\n    }\n"
                         b"    fun c(): Int = box.parseM(\"z\")\n"
                         b"    fun neg(b: Box) = !b.ok()\n"
                         b"    fun o(b: Box) = Registry.register(b)\n"
                         b"    fun n(s: String): Int = s.parseM()\n}\n"),
    })
    await _build(graph)
    got = _confidence(graph, f"{KT}/Use.kt")
    assert got == {f"{KT}/Box.kt::method:Box.parseM": "INFERRED", f"{KT}/Box.kt::method:Box.ok": "INFERRED",
                   f"{KT}/Registry.kt::method:Registry.register": "EXTRACTED", f"{KT}/Box.kt::class:Box": "INFERRED"}


@pytest.mark.asyncio
async def test_a_function_s_own_parameter_types_its_receiver(graph, index_file) -> None:
    await _repo(index_file, {
        f"{KT}/Box.kt": BOX,
        f"{KT}/Other.kt": b"package com.acme\n\nclass Other {\n    fun parseM(s: String): Int = 1\n}\n",
        f"{KT}/Use.kt": (b"package com.acme\n\nclass H {\n    fun fa(c: Box) = c.parseM(\"a\")\n"
                         b"    fun fb(c: Other) = c.parseM(\"b\")\n}\n"),
    })
    await _build(graph)
    assert _targets(graph, CALLS, f"{KT}/Use.kt") == {f"{KT}/Box.kt::method:Box.parseM",
                                                       f"{KT}/Other.kt::method:Other.parseM"}


@pytest.mark.asyncio
async def test_a_lambda_parameter_shadows_a_typed_property(graph, index_file) -> None:
    await _repo(index_file, {
        f"{KT}/Box.kt": BOX,
        f"{KT}/Use.kt": (b"package com.acme\n\nclass H(val b: Box) {\n    fun f(xs: List<Other>) {\n"
                         b"        xs.forEach { b -> b.parseM(\"x\") }\n        for (b in xs) b.ok()\n    }\n}\n"),
    })
    await _build(graph)
    assert _targets(graph, CALLS, f"{KT}/Use.kt") == set()


@pytest.mark.asyncio
async def test_a_test_root_sees_its_package_s_main_object(graph, index_file) -> None:
    await _repo(index_file, {
        "svc/src/main/kotlin/com/acme/Dispatcher.kt": b"package com.acme\n\nobject Dispatcher {\n    fun register(x: Int) {}\n}\n",
        "svc/src/test/kotlin/com/acme/DispatcherTest.kt": (b"package com.acme\n\nclass DispatcherTest {\n"
                                                           b"    fun t() {\n        Dispatcher.register(1)\n    }\n}\n"),
    })
    await _build(graph)
    assert _confidence(graph, "svc/src/test/kotlin/com/acme/DispatcherTest.kt") == {
        "svc/src/main/kotlin/com/acme/Dispatcher.kt::method:Dispatcher.register": "EXTRACTED"}


@pytest.mark.asyncio
async def test_a_match_in_another_module_is_inferred(graph, index_file) -> None:
    """Same package path in another Gradle module: likely the type, but only a guess from the path."""
    await _repo(index_file, {
        "svc-a/src/main/kotlin/com/acme/Config.kt": b"package com.acme\n\nobject Config {\n    fun load() {}\n}\n",
        "svc-b/src/main/kotlin/com/acme/App.kt": b"package com.acme\n\nclass App {\n    fun start() = Config.load()\n}\n",
    })
    await _build(graph)
    assert _confidence(graph, "svc-b/src/main/kotlin/com/acme/App.kt") == {
        "svc-a/src/main/kotlin/com/acme/Config.kt::method:Config.load": "INFERRED"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("imports", "linked"), [
    (b"import org.lib.Config\n", False), (b"import org.lib.Other as Config\n", False),
    (b"import org.lib.*\n", True), (b"import com.acme.Config\n", True), (b"import com.acme.Other as Config\n", False),
], ids=["explicit", "alias", "star", "own-package", "own-package-alias"])
async def test_a_kotlin_import_of_another_package_s_type_beats_the_package(graph, index_file, imports, linked) -> None:
    await _repo(index_file, {
        f"{KT}/Config.kt": b"package com.acme\n\nobject Config {\n    fun load() {}\n}\n",
        f"{KT}/App.kt": b"package com.acme\n\n" + imports + b"\nclass App {\n    fun start() = Config.load()\n}\n",
    })
    await _build(graph)
    assert bool(_targets(graph, CALLS, f"{KT}/App.kt")) is linked


@pytest.mark.asyncio
async def test_two_modules_defining_the_package_s_type_give_no_edge(graph, index_file) -> None:
    one = b"package com.acme\n\nobject Config {\n    fun load() {}\n}\n"
    await _repo(index_file, {
        "svc-a/src/main/kotlin/com/acme/Config.kt": one,
        "svc-c/src/main/kotlin/com/acme/Config.kt": one,
        "svc-b/src/main/kotlin/com/acme/App.kt": b"package com.acme\n\nclass App {\n    fun start() = Config.load()\n}\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "svc-b/src/main/kotlin/com/acme/App.kt") == set()


@pytest.mark.asyncio
async def test_java_same_package_static_call_without_import(graph, index_file) -> None:
    await _repo(index_file, {
        "src/com/acme/Registry.java": b"package com.acme;\npublic class Registry {\n  public static void register(int b) {}\n}\n",
        "src/com/other/Registry.java": b"package com.other;\npublic class Registry {\n  public static void register(int b) {}\n}\n",
        "src/com/acme/Use.java": b"package com.acme;\npublic class Use {\n  void f() { Registry.register(1); }\n}\n",
    })
    await _build(graph)
    assert _confidence(graph, "src/com/acme/Use.java") == {"src/com/acme/Registry.java::method:Registry.register":
                                                            "EXTRACTED"}


@pytest.mark.asyncio
async def test_a_java_import_of_another_package_beats_the_package_rule(graph, index_file) -> None:
    await _repo(index_file, {
        "src/com/acme/Registry.java": b"package com.acme;\npublic class Registry {\n  public static void register(int b) {}\n}\n",
        "src/com/other/Registry.java": b"package com.other;\npublic class Registry {\n  public static void register(int b) {}\n}\n",
        "src/com/acme/Use.java": (b"package com.acme;\nimport com.other.Registry;\npublic class Use {\n"
                                  b"  void f() { Registry.register(1); }\n}\n"),
    })
    await _build(graph)
    assert _targets(graph, CALLS, "src/com/acme/Use.java") == {"src/com/other/Registry.java::method:Registry.register"}


@pytest.mark.asyncio
async def test_scala_keeps_the_name_lookup(graph, index_file) -> None:
    """Scala is outside the package scope: two same-named objects stay ambiguous."""
    obj = b"object Registry {\n  def register(b: Int): Unit = {}\n}\n"
    await _repo(index_file, {
        "src/main/scala/com/acme/Registry.scala": b"package com.acme\n\n" + obj,
        "src/main/scala/com/other/Registry.scala": b"package com.other\n\n" + obj,
        "src/main/scala/com/acme/Use.scala": b"package com.acme\n\nclass Use {\n  def f(): Unit = Registry.register(1)\n}\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, "src/main/scala/com/acme/Use.scala") == set()


@pytest.mark.asyncio
async def test_a_negated_call_reaches_its_method(graph, index_file) -> None:
    await _repo(index_file, {
        f"{KT}/EmailNotifier.kt": (b"package com.acme\n\nclass EmailNotifier {\n    fun supports(m: String) = true\n"
                                   b"    fun send(m: String): Boolean {\n        if (!supports(m)) return false\n"
                                   b"        return true\n    }\n}\n"),
    })
    await _build(graph)
    assert _targets(graph, CALLS, f"{KT}/EmailNotifier.kt") == {f"{KT}/EmailNotifier.kt::method:EmailNotifier.supports"}


@pytest.mark.asyncio
async def test_a_package_qualified_parameter_type_never_reaches_the_own_package_s_type(graph, index_file) -> None:
    """`b: com.acme.other.Box` written beside a same-package `Box` (review F1): the other one, or no edge."""
    await _repo(index_file, {
        f"{KT}/Box.kt": BOX,
        f"{KT}/other/Box.kt": b"package com.acme.other\n\nclass Box {\n    fun ok(): Boolean = false\n}\n",
        f"{KT}/Use.kt": b"package com.acme\n\nclass U {\n    fun q(b: com.acme.other.Box) = b.ok()\n}\n",
    })
    await _build(graph)
    assert f"{KT}/Box.kt::method:Box.ok" not in _targets(graph, CALLS, f"{KT}/Use.kt")


@pytest.mark.asyncio
async def test_a_star_import_of_a_type_s_members_keeps_the_same_package_type(graph, index_file) -> None:
    """`import com.lib.Outer.*` imports Outer's members, not a type named `*` or `Outer` (review N6)."""
    await _repo(index_file, {
        f"{KT}/Outer.kt": b"package com.acme\n\nobject Outer {\n    fun load() {}\n}\n",
        f"{KT}/App.kt": b"package com.acme\n\nimport com.lib.Outer.*\n\nclass App {\n    fun start() = Outer.load()\n}\n",
    })
    await _build(graph)
    assert _targets(graph, CALLS, f"{KT}/App.kt") == {f"{KT}/Outer.kt::method:Outer.load"}


@pytest.mark.asyncio
async def test_modules_under_a_parent_src_folder_are_told_apart_by_the_last_src(graph, index_file) -> None:
    """`src/svc-a/src/main/...` and `src/svc-b/src/main/...` are two modules (review N5)."""
    await _repo(index_file, {
        "src/svc-a/src/main/kotlin/com/acme/Config.kt": b"package com.acme\n\nobject Config {\n    fun load() {}\n}\n",
        "src/svc-b/src/main/kotlin/com/acme/App.kt": (b"package com.acme\n\nclass App {\n"
                                                      b"    fun start() = Config.load()\n}\n"),
    })
    await _build(graph)
    assert _confidence(graph, "src/svc-b/src/main/kotlin/com/acme/App.kt") == {
        "src/svc-a/src/main/kotlin/com/acme/Config.kt::method:Config.load": "INFERRED"}


NESTED_JAVA = {
    "src/com/x/Holder.java": (b"package com.x;\npublic class Holder {\n  public static final class Builder {\n"
                              b"    public Holder build() { return new Holder(); }\n  }\n}\n"),
    "src/com/y/Other.java": (b"package com.y;\npublic class Other {\n  public static class Builder {\n"
                             b"    public Other build() { return new Other(); }\n  }\n}\n"),
}
NESTED_KT = {
    f"{KT}/Dialogs.kt": b"package com.acme\n\nclass Prefs {\n    class Builder {\n        fun build(): Prefs = Prefs()\n    }\n}\n",
    f"{KT}/other/Cfg.kt": b"package com.acme.other\n\nclass Cfg {\n    class Builder {\n        fun build(): Cfg = Cfg()\n    }\n}\n",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(("files", "use", "src", "linked"), [
    (NESTED_JAVA, "src/com/x/Use.java", b"package com.x;\nimport com.google.common.collect.ImmutableSet;\n"
     b"public class Use {\n  Object f() {\n    ImmutableSet.Builder<String> b = ImmutableSet.builder();\n"
     b"    return b.build();\n  }\n}\n", None),
    (NESTED_JAVA, "src/com/x/Use.java", b"package com.x;\npublic class Use {\n"
     b"  Object f(Holder.Builder b) { return b.build(); }\n}\n", "src/com/x/Holder.java::method:Holder.Builder.build"),
    (NESTED_JAVA, "src/com/x/Use.java", b"package com.x;\npublic class Use {\n"
     b"  Object f(Builder b) { return b.build(); }\n}\n", None),
    (NESTED_KT, f"{KT}/Screen.kt", b"package com.acme\n\nimport android.app.AlertDialog\n\nclass Screen {\n"
     b"    fun show(b: AlertDialog.Builder) {\n        b.build()\n    }\n}\n", None),
    (NESTED_KT, f"{KT}/Screen.kt", b"package com.acme\n\nclass Screen {\n"
     b"    fun show(b: Prefs.Builder?) {\n        b?.build()\n    }\n}\n", f"{KT}/Dialogs.kt::method:Prefs.Builder.build"),
], ids=["java-library-outer", "java-own-outer", "java-bare", "kotlin-library-outer", "kotlin-own-outer"])
async def test_a_nested_type_is_matched_with_its_outer_type(graph, index_file, files, use, src, linked) -> None:
    """`ImmutableSet.Builder` / `AlertDialog.Builder` never reach a same-package class's own nested `Builder`
    (QA I1); the app's own `Prefs.Builder` does, and a bare `Builder` means no other class's nested one."""
    await _repo(index_file, {**files, use: src})
    await _build(graph)
    assert _targets(graph, CALLS, use) == ({linked} if linked else set())


@pytest.mark.asyncio
async def test_a_nested_static_call_is_matched_with_its_outer_type(graph, index_file) -> None:
    nested = b"  public static class Builder {\n    public static void make() {}\n  }\n}\n"
    await _repo(index_file, {
        "src/com/x/Holder.java": b"package com.x;\npublic class Holder {\n" + nested,
        "src/com/x/Spare.java": b"package com.x;\npublic class Spare {\n" + nested,
        "src/com/x/Use.java": (b"package com.x;\npublic class Use {\n"
                               b"  void f() { Holder.Builder.make(); Lib.Builder.make(); }\n}\n"),
    })
    await _build(graph)
    assert _targets(graph, CALLS, "src/com/x/Use.java") == {"src/com/x/Holder.java::method:Holder.Builder.make"}


@pytest.mark.asyncio
async def test_a_java_package_qualified_type_names_its_package(graph, index_file) -> None:
    box = b"public class Box {\n  public boolean ok() { return true; }\n}\n"
    await _repo(index_file, {
        "src/com/acme/Box.java": b"package com.acme;\n" + box,
        "src/com/other/Box.java": b"package com.other;\n" + box,
        "src/com/acme/Use.java": (b"package com.acme;\npublic class Use {\n"
                                  b"  boolean f(com.other.Box b) { return b.ok(); }\n}\n"),
    })
    await _build(graph)
    assert "src/com/acme/Box.java::method:Box.ok" not in _targets(graph, CALLS, "src/com/acme/Use.java")


@pytest.mark.asyncio
async def test_a_caught_name_hides_a_typed_parameter_only_in_its_catch_block(graph, index_file) -> None:
    """`e.ok()` in the `try` is the parameter's; in `catch (e)` it is the exception's (QA minor miss)."""
    await _repo(index_file, {
        f"{KT}/Box.kt": BOX,
        f"{KT}/Use.kt": (b"package com.acme\n\nclass U {\n    fun f(e: Box) {\n        try {\n            e.ok()\n"
                         b"        } catch (e: Exception) {\n            e.parseM(\"x\")\n        }\n    }\n}\n"),
    })
    await _build(graph)
    assert _targets(graph, CALLS, f"{KT}/Use.kt") == {f"{KT}/Box.kt::method:Box.ok"}


@pytest.mark.asyncio
async def test_a_function_s_names_keep_their_types_in_its_catch_block(graph, index_file) -> None:
    await _repo(index_file, {
        f"{KT}/Box.kt": BOX,
        f"{KT}/Other.kt": b"package com.acme\n\nclass Other {\n    fun ok(): Boolean = false\n}\n",
        f"{KT}/Use.kt": (b"package com.acme\n\nclass U {\n    fun f(b: Box) {\n        try { } catch (e: Exception) {\n"
                         b"            b.ok()\n        }\n    }\n    fun g(b: Other) = b.ok()\n}\n"),
    })
    await _build(graph)
    assert _targets(graph, CALLS, f"{KT}/Use.kt") == {f"{KT}/Box.kt::method:Box.ok", f"{KT}/Other.kt::method:Other.ok"}


@pytest.mark.asyncio
async def test_two_modules_defining_the_package_s_type_prefer_the_caller_s_own(graph, index_file) -> None:
    timer = b"package com.acme\n\nclass Timer {\n    fun start() {}\n}\n"
    await _repo(index_file, {
        "app/src/main/kotlin/com/acme/Timer.kt": timer,
        "lib/src/main/kotlin/com/acme/Timer.kt": timer,
        "app/src/main/kotlin/com/acme/Ticker.kt": (b"package com.acme\n\nclass Ticker(val t: Timer) {\n"
                                                   b"    fun tick() = t.start()\n}\n"),
    })
    await _build(graph)
    assert _targets(graph, CALLS, "app/src/main/kotlin/com/acme/Ticker.kt") == {
        "app/src/main/kotlin/com/acme/Timer.kt::method:Timer.start"}


@pytest.mark.asyncio
async def test_a_nested_name_written_with_two_outer_types_gives_no_edge(graph, index_file) -> None:
    """`Holder.Builder a` and `Lib.Builder b` in one file: the table holds one bare `Builder`, so neither the
    package's top-level `Builder` nor `Holder.Builder` is taken for `b`."""
    await _repo(index_file, {
        **NESTED_JAVA,
        "src/com/x/Builder.java": b"package com.x;\npublic class Builder {\n  public Object build() { return null; }\n}\n",
        "src/com/x/Use.java": (b"package com.x;\npublic class Use {\n"
                               b"  Object f(Holder.Builder a, Lib.Builder b) { return b.build(); }\n}\n"),
    })
    await _build(graph)
    assert _targets(graph, CALLS, "src/com/x/Use.java") == set()


@pytest.mark.parametrize(("params", "qualifier"), [
    (b"Holder.Builder a, Holder.Builder b", "Holder"), (b"Holder.Builder a, Lib.Builder b", ""),
    (b"Holder.Builder a, Builder b", ""), (b"com.acme.Builder a", "com.acme"), (b"Builder a", None),
], ids=["one-outer", "two-outers", "outer-and-bare", "package", "bare"])
def test_the_java_table_keeps_how_a_type_is_written(params, qualifier) -> None:
    src = b"class U { void f(" + params + b") {} }\n"
    cfg = config_for_language("java")
    table: dict[str, str] = {}
    _collect_type_table_java(_get_parser(cfg).parse(src).root_node, src, table, cfg)
    assert table.get("a") == "Builder"
    assert table.get(f"{kotlin.QUALIFIED}Builder") == qualifier


@pytest.mark.asyncio
async def test_a_nested_call_through_another_package_or_outer_chain_is_not_the_local_type(graph, index_file) -> None:
    """`com.external.Holder.Builder.make()` and `Deep.Holder.Builder.make()` name no `Holder.Builder` of this package:
    the whole qualifier (package, then each enclosing type) must match (review)."""
    nested = b"  public static class Builder {\n    public static void make() {}\n  }\n}\n"
    await _repo(index_file, {
        "src/com/x/Holder.java": b"package com.x;\npublic class Holder {\n" + nested,
        "src/com/x/Use.java": (b"package com.x;\npublic class Use {\n"
                               b"  void f() { com.external.Holder.Builder.make(); Deep.Holder.Builder.make(); }\n}\n"),
        "src/com/x/Use2.java": (b"package com.x;\npublic class Use2 {\n"
                                b"  void f() { com.x.Holder.Builder.make(); }\n}\n"),
    })
    await _build(graph)
    assert _targets(graph, CALLS, "src/com/x/Use.java") == set()
    assert _targets(graph, CALLS, "src/com/x/Use2.java") == {"src/com/x/Holder.java::method:Holder.Builder.make"}
