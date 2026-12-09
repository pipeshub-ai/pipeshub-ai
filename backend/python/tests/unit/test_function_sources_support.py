"""``tests/support/function_sources`` cuts each function's text exactly as ``ast.get_source_segment`` does.

The parser counts a line only at ``\\r\\n``, ``\\r`` or ``\\n``; ``str.splitlines`` also breaks at a form feed, a vertical tab, the file, group and record
separators, U+0085, U+2028 and U+2029, which moves every later line number. A string or comment holding one of them must not shift the cut.
"""

from __future__ import annotations

import ast

import pytest

from tests.support.function_sources import functions_of_source, split_lines

ODD = ["\f", "\v", "\x1c", "\x1d", "\x1e", "\x85", " ", " "]


def _reference(source: str) -> dict[str, str]:
    return {n.name: ast.get_source_segment(source, n) or "" for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}


@pytest.mark.parametrize("char", ODD, ids=lambda c: f"U+{ord(c):04X}")
def test_a_character_the_parser_does_not_break_a_line_at_does_not_shift_the_cut(char: str) -> None:
    source = f'def before():\n    return "a{char}b"\n\n\n# a comment{char}with it\ndef after(x):\n    return x + 1\n\n\nasync def last():\n    return "é{char}ü"\n'
    assert functions_of_source(source) == _reference(source)
    assert functions_of_source(source)["after"].endswith("return x + 1")


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_each_line_ending_the_parser_knows_is_a_break(newline: str) -> None:
    source = newline.join(["def a():", "    return 1", "", "def b():", "    return ' '", ""])
    assert functions_of_source(source) == _reference(source)


def test_the_lines_keep_their_endings_and_a_last_line_without_one() -> None:
    assert split_lines("a\f\nb\r\nc\rd") == [b"a\f\n", b"b\r\n", b"c\r", b"d"]
    assert split_lines("") == []


def test_the_memoised_table_is_read_only() -> None:
    """Shared by every test of a process, so none may change what a later one is handed."""
    table = functions_of_source("def a():\n    return 1\n")
    with pytest.raises(TypeError):
        table["a"] = "def a(): return 2"  # type: ignore[index]
    assert functions_of_source("def a():\n    return 1\n")["a"] == "def a():\n    return 1"
