"""Reading a Python `@property` runs its getter, and assigning it runs its setter: CALLS edges.

`obj.name` names no call node, so a property's getter had no callers at all, whether read on `self`, on an
inherited property, or on a typed receiver.
"""
import pytest

from app.config.constants.arangodb import RecordRelations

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
