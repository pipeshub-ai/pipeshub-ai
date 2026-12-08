"""The source text of every function of a module, read and parsed once per process.

A guard over a provider file (about 30,000 lines, 1,000 functions) that calls ``ast.get_source_segment`` per function splits the whole file
again for each call, and one that builds the table again for each function it checks parses the file again for each: minutes on a loaded runner.
Here the file is parsed once, split into lines once, and each function's text is cut from those lines, exactly as ``ast.get_source_segment`` does.
"""

from __future__ import annotations

import ast
import re
from functools import lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


def split_lines(source: str) -> list[bytes]:
    """The lines of ``source`` as the parser counts them: ended by ``\\r\\n``, ``\\r`` or ``\\n`` only (``str.splitlines`` also ends one at a form feed,
    a vertical tab, U+0085, U+2028 and U+2029, which would move every later line number), each encoded for the parser's byte columns."""
    return [line.encode() for line in _LINE.findall(source)]


def segment(lines: list[bytes], node: ast.AST) -> str:
    """The text of ``node``: what ``ast.get_source_segment`` returns, from lines split (and encoded) once."""
    first, last = node.lineno - 1, node.end_lineno - 1      # type: ignore[attr-defined]
    start, end = node.col_offset, node.end_col_offset       # type: ignore[attr-defined]
    if first == last:
        return lines[first][start:end].decode()
    parts = [lines[first][start:], *lines[first + 1:last], lines[last][:end]]
    return b"".join(parts).decode()


@lru_cache(maxsize=None)
def functions_of_source(source: str) -> Mapping[str, str]:
    """name -> text of every (async) function in ``source``; a later function of the same name replaces an earlier one, as in the guards' own dict.
    Memoised by the source text itself and read-only, so no test can change what a later one is handed: it needs no reset between tests."""
    tree = ast.parse(source)
    lines = split_lines(source)
    return MappingProxyType(
        {n.name: segment(lines, n) for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}
    )


@lru_cache(maxsize=None)
def functions_of_file(path: Path) -> Mapping[str, str]:
    """:func:`functions_of_source` of the text of ``path``."""
    return functions_of_source(path.read_text())
