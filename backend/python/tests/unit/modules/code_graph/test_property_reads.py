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
