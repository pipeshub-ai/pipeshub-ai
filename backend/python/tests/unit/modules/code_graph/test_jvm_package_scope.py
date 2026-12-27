"""JVM package scope: a Java or Kotlin file sees its own package's types without an import (the package read from
the path, source roots dropped), which types Kotlin receivers and resolves same-package static and object calls.
A match in another module (the path before the last `src/`) is INFERRED; a Kotlin explicit import of another
package's type beats the package."""
import pytest

from app.config.constants.arangodb import RecordRelations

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
    (b"import org.lib.*\n", True), (b"import com.acme.Config\n", True),
], ids=["explicit", "alias", "star", "own-package"])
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
