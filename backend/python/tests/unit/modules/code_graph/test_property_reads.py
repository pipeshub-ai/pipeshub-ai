"""Reading a Python `@property` runs its getter, and assigning it runs its setter: CALLS edges.

`obj.name` names no call node, so a property's getter had no callers at all, whether read on `self`, on an
inherited property, or on a typed receiver.
"""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.code_file_parser import CodeFileParser

from .test_import_binding import _build

CALLS = RecordRelations.CALLS.value

pytestmark = pytest.mark.asyncio

BOX = b'''
class Base:
    @property
    def size(self):
        return 1


class Box(Base):
    plain = 0

    @property
    def name(self):
        return self._name

    @name.setter
    def name(self, value):
        self._name = value

    def show(self):
        return self.name, self.size, self.plain, self._name


def use(box: Box, other):
    box.name = "x"
    return box.name.upper(), box.size, other.name
'''


async def test_a_property_read_calls_its_getter_and_an_assignment_its_setter(graph, index_file) -> None:
    await index_file("recB", "app/box.py", BOX, "python")
    await _build(graph)
    edges = set()
    for edge in graph.code_edges(CALLS):
        src, dst = (graph.blocks[edge[k].split("/", 1)[1]]["qualifiedName"] for k in ("_from", "_to"))
        edges.add((src, dst))
    assert edges == {
        ("method:Box.show", "method:Box.name"),
        ("method:Box.show", "method:Base.size"),       # inherited
        ("function:use", "method:Box.name"),          # a typed receiver
        ("function:use", "method:Box.name#2"),        # `box.name = ...` runs the setter
        ("function:use", "method:Base.size"),
    }  # `self.plain`, `self._name` are no properties; `other.name` has no type, so no guess by name


ROLES = b'''
class P:
    @property
    def a(self):
        return 1

    @a.deleter
    def a(self):
        pass

    @a.setter
    def a(self, value):
        pass

    @property
    def gone(self):
        return 1

    @gone.deleter
    def gone(self):
        pass

    @property
    def ro(self):
        return 1

    @property
    def n(self):
        return 1

    @n.setter
    def n(self, value):
        pass

    def run(self, items, f):
        self.a = 1
        self.gone = 1
        self.ro = 1
        self.n += 1
        self.a, (self.n, self.gone) = 1, (2, 3)
        first, *self.a = [1, 2]
        for first, *self.a in items:
            pass
        for self.n in items:
            pass
        with f as self.n:
            pass
        del self.ro
'''


async def test_a_write_runs_the_setter_never_a_deleter_or_a_getter(graph, index_file) -> None:
    # Tuple, `for` and `with` targets are writes; a deleter declared before the setter, a deleter-only or a
    # read-only property takes no write (Python raises); `del` is no read; `+=` reads and writes.
    await index_file("recP", "app/p.py", ROLES, "python")
    await _build(graph)
    edges = set()
    for edge in graph.code_edges(CALLS):
        src, dst = (graph.blocks[edge[k].split("/", 1)[1]]["qualifiedName"] for k in ("_from", "_to"))
        if src == "method:P.run":
            edges.add(dst)
    assert edges == {"method:P.a#3", "method:P.n", "method:P.n#2"}


BASE_ELSEWHERE = b'''
class Base:
    @property
    def name(self):
        return self._name

    @name.setter
    def name(self, value):
        self._name = value
'''

SUB = b'''
from app.base import Base


class Sub(Base):
    def __init__(self):
        self.name = "x"
        self.count = 0

    def show(self, d: dict):
        return self.name, self.count, d.keys
'''


async def test_a_property_of_a_base_in_another_file_is_still_reached(graph, index_file) -> None:
    # Sub assigns `self.name`, but its base is in another file and may (here does) make it a property.
    await index_file("recB", "app/base.py", BASE_ELSEWHERE, "python")
    await index_file("recS", "app/sub.py", SUB, "python")
    await _build(graph)
    edges = set()
    for edge in graph.code_edges(CALLS):
        src, dst = (graph.blocks[edge[k].split("/", 1)[1]]["qualifiedName"] for k in ("_from", "_to"))
        edges.add((src, dst))
    assert edges == {("method:Sub.__init__", "method:Base.name#2"), ("method:Sub.show", "method:Base.name")}


def _access_facts(source: bytes) -> set[tuple[str, str]]:
    container = CodeFileParser().parse_to_blocks(source, "m.py", "app/m.py", "python")
    return {(fact["toName"], fact["context"]) for block in container.blocks
            for fact in (block.code_metadata.pending_edges if block.code_metadata else None) or ()
            if fact.get("context") in ("read", "write")}


def test_a_closed_class_own_plain_attribute_and_a_builtin_typed_receiver_give_no_fact() -> None:
    # Box's hierarchy is all in this file and has no `_name` property: `self._name` is a plain attribute.
    facts = _access_facts(BOX)
    assert ("_name", "read") not in facts and ("_name", "write") not in facts
    assert ("name", "read") in facts and ("plain", "read") in facts  # a property; a class field it never assigns
    # Sub's base is elsewhere, so its own `self.count` is kept; `d: dict` is no repo type.
    facts = _access_facts(SUB)
    assert ("count", "write") in facts and ("keys", "read") not in facts


CHAIN = b'''
class Engine:
    @property
    def power(self):
        return 1

    def start(self):
        return 2


class Car:
    @property
    def engine(self) -> Engine:
        return Engine()

    def go(self):
        self.engine.start()
        return self.engine.power
'''


async def test_a_property_read_through_a_chained_receiver(graph, index_file) -> None:
    await index_file("recC", "app/car.py", CHAIN, "python")
    await _build(graph)
    edges = set()
    for edge in graph.code_edges(CALLS):
        src, dst = (graph.blocks[edge[k].split("/", 1)[1]]["qualifiedName"] for k in ("_from", "_to"))
        if src == "method:Car.go":
            edges.add((src, dst))
    assert edges == {("method:Car.go", "method:Car.engine"), ("method:Car.go", "method:Engine.start"),
                     ("method:Car.go", "method:Engine.power")}


ALIASED = b'''
from functools import cached_property as fcp


class Cfg:
    @fcp
    def value(self):
        return 1

    def use(self):
        return self.value
'''


async def test_a_property_decorator_imported_under_an_alias(graph, index_file) -> None:
    await index_file("recA", "app/cfg.py", ALIASED, "python")
    await _build(graph)
    assert {(graph.blocks[e["_from"].split("/", 1)[1]]["qualifiedName"],
             graph.blocks[e["_to"].split("/", 1)[1]]["qualifiedName"]) for e in graph.code_edges(CALLS)} == {
        ("method:Cfg.use", "method:Cfg.value")}


INHERITED_SETTER = b'''
class Base:
    @property
    def x(self):
        return 1


class Child(Base):
    @Base.x.setter
    def x(self, value):
        pass


def use(c: Child):
    c.x = 1
    return c.x
'''


async def test_a_subclass_setter_on_the_base_property_reads_the_base_getter(graph, index_file) -> None:
    # `@Base.x.setter` in Child copies Base's getter: a read runs Base.x, a write Child's own setter.
    await index_file("recI", "app/i.py", INHERITED_SETTER, "python")
    await _build(graph)
    assert {(graph.blocks[e["_from"].split("/", 1)[1]]["qualifiedName"],
             graph.blocks[e["_to"].split("/", 1)[1]]["qualifiedName"]) for e in graph.code_edges(CALLS)} == {
        ("function:use", "method:Base.x"), ("function:use", "method:Child.x")}


ANNOTATED = b'''
class A:
    @property
    def x(self):
        return 1

    @x.setter
    def x(self, value):
        pass

    def declare(self):
        self.x: int

    def assign(self):
        self.x: int = 2
'''


def test_an_annotation_without_a_value_is_no_write() -> None:
    # `self.x: int` assigns nothing; `self.x: int = 2` runs the setter.
    container = CodeFileParser().parse_to_blocks(ANNOTATED, "a.py", "app/a.py", "python")
    facts = {(block.name, fact["context"]) for block in container.blocks
             for fact in (block.code_metadata.pending_edges if block.code_metadata else None) or ()
             if fact.get("toName") == "x" and fact.get("context") in ("read", "write")}
    assert facts == {("assign", "write")}


CONSTRUCTED = b'''
class Engine:
    @property
    def power(self):
        return 1


def use():
    return Engine().power
'''


async def test_a_property_read_on_a_constructed_receiver(graph, index_file) -> None:
    await index_file("recE", "app/e.py", CONSTRUCTED, "python")
    await _build(graph)
    assert ("function:use", "method:Engine.power") in {
        (graph.blocks[e["_from"].split("/", 1)[1]]["qualifiedName"],
         graph.blocks[e["_to"].split("/", 1)[1]]["qualifiedName"]) for e in graph.code_edges(CALLS)}


ROLE_CHAIN = b'''
class A:
    @property
    def x(self):
        return 1

    @x.setter
    def x(self, value):
        pass


class B(A):
    @A.x.setter
    def x(self, value):
        pass


class D(B):
    @B.x.deleter
    def x(self):
        pass


class G(A):
    @A.x.getter
    def x(self):
        return 2


def use_d(d: D):
    d.x = 1


def use_g(g: G):
    g.x = 1
    return g.x
'''


async def test_a_copied_property_keeps_the_nearest_setter_and_getter(graph, index_file) -> None:
    # D's `.deleter` copies B's property, whose setter is B's own; G's `.getter` copies A's, whose setter is A's.
    await index_file("recR", "app/r.py", ROLE_CHAIN, "python")
    await _build(graph)
    assert {(graph.blocks[e["_from"].split("/", 1)[1]]["qualifiedName"],
             graph.blocks[e["_to"].split("/", 1)[1]]["qualifiedName"]) for e in graph.code_edges(CALLS)} == {
        ("function:use_d", "method:B.x"), ("function:use_g", "method:A.x#2"), ("function:use_g", "method:G.x")}


DONOR_AND_LOCAL = b'''
class A:
    @property
    def x(self):
        return 1


class B:
    @property
    def x(self):
        return 2


class C(A, B):
    @B.x.setter
    def x(self, value):
        pass


class Base:
    @property
    def y(self):
        return 1


class Child(Base):
    @Base.y.getter
    def y(self):
        return 2

    @y.setter
    def y(self, value):
        pass


class Box:
    @property
    def z(self):
        return 1

    @z.setter
    def z(self, value):
        pass

    @z.getter
    def z(self):
        return 3


def use(c: C, child: Child, box: Box):
    c.x = 1
    child.y = 1
    box.z = 1
    return c.x, child.y, box.z
'''


async def test_a_property_is_what_its_decorators_build_in_order(graph, index_file) -> None:
    # `@B.x.setter` copies B's property, not the first base's; a later `@y.setter` / an earlier `@z.setter` in the
    # class itself is the setter, whatever `.getter` copy comes around it.
    await index_file("recD", "app/d.py", DONOR_AND_LOCAL, "python")
    await _build(graph)
    assert {(graph.blocks[e["_from"].split("/", 1)[1]]["qualifiedName"],
             graph.blocks[e["_to"].split("/", 1)[1]]["qualifiedName"]) for e in graph.code_edges(CALLS)} == {
        ("function:use", "method:C.x"), ("function:use", "method:B.x"),
        ("function:use", "method:Child.y#2"), ("function:use", "method:Child.y"),
        ("function:use", "method:Box.z#3"), ("function:use", "method:Box.z")}


PARENTHESIZED = b'''
class A:
    @property
    def x(self):
        return 1

    @x.setter
    def x(self, value):
        pass

    @x.deleter
    def x(self):
        pass

    def assign(self):
        (self.x) = 1

    def bind(self, f):
        with f as (self.x):
            pass

    def drop(self):
        del (self.x)
'''


def test_a_parenthesized_target_is_still_a_write() -> None:
    # `(self.x) = 1` and `with f as (self.x)` assign; `del (self.x)` reads nothing.
    container = CodeFileParser().parse_to_blocks(PARENTHESIZED, "a.py", "app/a.py", "python")
    facts = {(block.name, fact["context"]) for block in container.blocks
             for fact in (block.code_metadata.pending_edges if block.code_metadata else None) or ()
             if fact.get("toName") == "x" and fact.get("context") in ("read", "write")}
    assert facts == {("assign", "write"), ("bind", "write")}


TYPING_NAMED = b'''
from typing import Mapping


class Sequence:
    @property
    def x(self):
        return 1


def use(v: Sequence, m: Mapping):
    return v.x, m.x
'''


async def test_a_repository_class_with_a_typing_name_is_a_typed_receiver(graph, index_file) -> None:
    # `Sequence` here is the file's own class; `Mapping` is typing's, so `m.x` stays untyped.
    await index_file("recT", "app/t.py", TYPING_NAMED, "python")
    await _build(graph)
    assert {(graph.blocks[e["_from"].split("/", 1)[1]]["qualifiedName"],
             graph.blocks[e["_to"].split("/", 1)[1]]["qualifiedName"]) for e in graph.code_edges(CALLS)} == {
        ("function:use", "method:Sequence.x")}


WRAPPED_TARGETS = b'''
class A:
    @property
    def x(self):
        return 1

    @x.setter
    def x(self, value):
        pass

    @x.deleter
    def x(self):
        pass

    def bind(self, cm):
        with cm() as [self.x]:
            pass

    def drop(self):
        del (self.x, self.x)

    def loop(self):
        for v in [self.x]:
            pass

    def index(self):
        del self.x[0]

    def build(self):
        y = [self.x]
        return y
'''


def test_a_list_or_tuple_wrapped_target_is_a_write_or_nothing() -> None:
    # `with cm() as [self.x]` assigns, `del (self.x, ...)` reads nothing; a list or tuple holding a value reads it.
    container = CodeFileParser().parse_to_blocks(WRAPPED_TARGETS, "a.py", "app/a.py", "python")
    facts = {(block.name, fact["context"]) for block in container.blocks
             for fact in (block.code_metadata.pending_edges if block.code_metadata else None) or ()
             if fact.get("toName") == "x" and fact.get("context") in ("read", "write")}
    assert facts == {("bind", "write"), ("loop", "read"), ("index", "read"), ("build", "read")}
