"""Which of a name's several definitions in one Python file is the plain-named one, and what callers reach.

pytest's `raises` is two `@overload` stubs then the body: the plain `function:raises` was a stub, and the
other two names left the import of `raises` ambiguous.
"""
import pytest

from app.config.constants.arangodb import RecordRelations
from app.modules.parsers.code_parser.code_file_parser import CodeFileParser
from app.modules.parsers.code_parser.engine import parse_code

from .test_import_binding import _build, _targets

CALLS = RecordRelations.CALLS.value

LIB = b'''
from typing import overload


@overload
def raises(exc: type) -> None: ...


@typing.overload
def raises(exc: type, func: object) -> None: ...


def raises(exc, func=None):
    return "impl"


def again():
    return 1


def again():
    return "last"


class Box:
    @property
    def size(self):
        return "getter"

    @size.setter
    def size(self, value):
        pass


@overload
def only_stubs(x: int) -> int: ...


@overload
def only_stubs(x: str) -> str: ...
'''

USER = b'''
from app.lib import raises, again, Box


def use():
    raises(ValueError)
    again()
    return Box().size
'''


def _names(src: bytes, language: str) -> dict[str, str]:
    symbols = parse_code(src, language).symbols
    return dict(zip(CodeFileParser()._qualified_names(symbols, language), (s.text for s in symbols), strict=True))


def test_the_plain_name_is_the_definition_the_name_is_bound_to() -> None:
    names = _names(LIB, "python")
    assert "impl" in names["function:raises"]
    assert "overload" in names["function:raises#2"] and "overload" in names["function:raises#3"]
    assert "last" in names["function:again"] and "return 1" in names["function:again#2"]
    assert "getter" in names["method:Box.size"] and "setter" in names["method:Box.size#2"]
    assert "x: int" in names["function:only_stubs"]  # no implementation: the first keeps the plain name


def test_another_language_keeps_the_first_as_the_plain_name() -> None:
    src = b"function f() { return 1; }\nfunction f() { return 2; }\n"
    names = _names(src, "javascript")
    assert "return 1" in names["function:f"]


@pytest.mark.asyncio
async def test_callers_reach_the_plain_definition(graph, index_file) -> None:
    await index_file("recL", "app/lib.py", LIB, "python")
    await index_file("recU", "app/user.py", USER, "python")
    await _build(graph)
    assert _targets(graph, CALLS, "app/user.py") >= {"app/lib.py::function:raises", "app/lib.py::function:again"}
    assert not any("#" in t for t in _targets(graph, CALLS, "app/user.py"))


def _raises_rows(version: str) -> list[dict]:
    return [{"_key": f"b{n}", "recordId": "recL", "name": "raises", "kind": "function", "language": "python",
             "qualifiedName": "function:raises" + (f"#{n}" if n > 1 else ""), "parserVersion": version}
            for n in (1, 2, 3)]


def test_only_blocks_parsed_under_the_new_naming_are_shadowed() -> None:
    from app.modules.code_graph.symbol_index import build_symbol_index

    # Before 2026.12.9 the first definition held the plain name and `raises#3` was the body callers ran: an edge
    # rebuild on blocks not yet re-parsed must not drop it.
    old = build_symbol_index(_raises_rows("2026.11.25"), {"recL": "app/lib.py"})
    assert not old.shadowed and sorted(old.candidates("raises")) == ["b1", "b2", "b3"]
    new = build_symbol_index(_raises_rows("2026.12.9"), {"recL": "app/lib.py"})
    assert new.shadowed == {"b2", "b3"} and new.candidates("raises") == ["b1"]
    assert build_symbol_index(_raises_rows("2026.12.10"), {"recL": "app/lib.py"}).shadowed == {"b2", "b3"}


REDEFINED_CLASS = b'''
class C:
    def f(self):
        return "old f"

    def g(self):
        return self.f()


Old = C


class C:
    def f(self):
        return "new f"

    def f(self):
        return "newer f"
'''


def test_a_method_is_shadowed_only_within_its_own_class_definition() -> None:
    names = _names(REDEFINED_CLASS, "python")
    assert "old f" in names["method:C#2.f"] and "old f" in names["class:C#2"]
    assert "newer f" in names["method:C.f"] and "return \"new f\"" in names["method:C.f#2"]


@pytest.mark.asyncio
async def test_self_reaches_the_method_of_its_own_class_definition(graph, index_file) -> None:
    await index_file("recC", "app/c.py", REDEFINED_CLASS, "python")
    await _build(graph)
    assert _targets(graph, CALLS, "app/c.py") == {"app/c.py::method:C#2.f"}


def test_definitions_in_if_branches_stay_distinct_from_the_module_level_one() -> None:
    src = b"if X:\n    def f():\n        return 1\nelse:\n    def f():\n        return 2\n\n\ndef f():\n    return 3\n"
    names = _names(src, "python")
    assert "return 3" in names["function:f"] and {"function:f#2", "function:f#3"} <= names.keys()


BRANCH_LIB = b'class K:\n    def f(self):\n        pass\n\n\ndef g():\n    if X:\n        def f():\n            pass\n\n\ndef f():\n    return 0\n\n\nif X:\n    def f():\n        return 1\nelse:\n    def f():\n        return 2\n'


@pytest.mark.asyncio
async def test_a_module_attribute_reaches_a_definition_in_a_module_level_branch(graph, index_file) -> None:
    await index_file("recB", "app/lib.py", BRANCH_LIB, "python")
    await index_file("recU", "app/user.py", b"import app.lib as m\n\n\ndef use():\n    return m.f()\n", "python")
    await _build(graph)
    assert _targets(graph, CALLS, "app/user.py") == {"app/lib.py::function:f"}
