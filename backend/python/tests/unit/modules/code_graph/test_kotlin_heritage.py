"""Kotlin heritage: `: Base()` is INHERITS, `: Iface` and `Iface by impl` are IMPLEMENTS, an interface's supertypes
are INHERITS; OVERRIDES follow the edges."""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.engine import parse_code

from .test_import_binding import _build, _targets

INHERITS = RecordRelations.INHERITS.value
IMPLEMENTS = RecordRelations.IMPLEMENTS.value
OVERRIDES = RecordRelations.OVERRIDES.value


def _facts(source: bytes) -> list[tuple]:
    return [(f.relation, f.to_name, f.qualified_prefix) for f in parse_code(source, "kotlin").pending
            if f.relation in (INHERITS, IMPLEMENTS)]


def test_delegation_specifiers_are_heritage_facts() -> None:
    src = (b"class Gen : Base<String>(), Iface<String>\n"
           b"class Del(impl: Pet) : Pet by impl\n"
           b"interface Sub : Iface<Int>, Other\n"
           b"object O : Base()\n"
           b"class Q : k.v.Base<Int>(), a.Pet\n")
    assert _facts(src) == [
        (INHERITS, "Base", None), (IMPLEMENTS, "Iface", None),
        (IMPLEMENTS, "Pet", None),
        (INHERITS, "Iface", None), (INHERITS, "Other", None),
        (INHERITS, "Base", None),
        (INHERITS, "Base", "k.v"), (IMPLEMENTS, "Pet", "a"),
    ]


ZOO = {
    "src/zoo/Animal.kt": b"package zoo\n\nabstract class Animal {\n    abstract fun sound(): String\n}\n",
    "src/zoo/Pet.kt": b"package zoo\n\ninterface Pet {\n    fun name(): String\n}\n\ninterface Tame : Pet {\n"
                      b"    fun calm(): Unit\n}\n",
    "src/zoo/Dog.kt": b"package zoo\n\nopen class Dog : Animal(), Pet {\n    override fun sound(): String = \"woof\"\n\n"
                      b"    override fun name(): String = \"Dog\"\n}\n",
    "src/zoo/Cat.kt": b"package zoo\n\nclass Cat(p: Pet) : Pet by p, Tame {\n    override fun calm() {}\n}\n",
}


@pytest.mark.asyncio
async def test_heritage_and_overrides_are_edges(graph, index_file) -> None:
    for i, (path, src) in enumerate(ZOO.items()):
        await index_file(f"k{i}", path, src, "kotlin")
    await _build(graph)
    assert _targets(graph, INHERITS, "src/zoo/Dog.kt") == {"src/zoo/Animal.kt::class:Animal"}
    assert _targets(graph, IMPLEMENTS, "src/zoo/Dog.kt") == {"src/zoo/Pet.kt::class:Pet"}
    assert _targets(graph, OVERRIDES, "src/zoo/Dog.kt") == {"src/zoo/Animal.kt::method:Animal.sound",
                                                            "src/zoo/Pet.kt::method:Pet.name"}
    # An interface extending one stays INHERITS; `Pet by p` is IMPLEMENTS.
    assert _targets(graph, INHERITS, "src/zoo/Pet.kt") == {"src/zoo/Pet.kt::class:Pet"}
    assert _targets(graph, IMPLEMENTS, "src/zoo/Cat.kt") == {"src/zoo/Pet.kt::class:Pet", "src/zoo/Pet.kt::class:Tame"}
    assert _targets(graph, OVERRIDES, "src/zoo/Cat.kt") == {"src/zoo/Pet.kt::method:Tame.calm"}


@pytest.mark.asyncio
async def test_a_qualified_supertype_picks_among_same_named_classes(graph, index_file) -> None:
    """`Outer2.Inner()` names Outer2's nested class: the qualifier pins it, never the other Inner."""
    await index_file("a", "src/a/A.kt", b"package a\n\nclass Outer1 {\n    open class Inner\n}\n", "kotlin")
    await index_file("b", "src/b/B.kt", b"package b\n\nclass Outer2 {\n    open class Inner\n}\n", "kotlin")
    await index_file("q", "src/q/Q.kt", b"package q\n\nclass Q : Outer2.Inner()\n", "kotlin")
    await _build(graph)
    assert _targets(graph, INHERITS, "src/q/Q.kt") == {"src/b/B.kt::class:Outer2.Inner"}


@pytest.mark.asyncio
async def test_a_superclass_called_only_by_a_secondary_constructor_is_inherits(graph, index_file) -> None:
    """`class MyView : View { constructor(c: Int) : super(c) }` (Android): the one bare supertype is the superclass
    (review F5). With two bare supertypes which one is the class is unknown: both stay IMPLEMENTS."""
    assert _facts(b"class A : View {\n    constructor(c: Int) : super(c)\n}\n") == [(INHERITS, "View", None)]
    assert _facts(b"class B : View, I {\n    constructor(c: Int) : super(c)\n}\n") == [
        (IMPLEMENTS, "View", None), (IMPLEMENTS, "I", None)]
    assert _facts(b"class C(x: Int) : I {\n    constructor() : this(1)\n}\n") == [(IMPLEMENTS, "I", None)]
    await index_file("v", "v/View.kt", b"package v\n\nopen class View(c: Int) {\n    open fun draw() {}\n}\n", "kotlin")
    await index_file("m", "v/MyView.kt", b"package v\n\nclass MyView : View {\n    constructor(c: Int) : super(c)\n"
                     b"    override fun draw() {}\n}\n", "kotlin")
    await _build(graph)
    assert _targets(graph, INHERITS, "v/MyView.kt") == {"v/View.kt::class:View"}
    assert _targets(graph, IMPLEMENTS, "v/MyView.kt") == set()
    assert _targets(graph, OVERRIDES, "v/MyView.kt") == {"v/View.kt::method:View.draw"}
