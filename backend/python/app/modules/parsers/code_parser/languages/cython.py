"""Cython (.pyx/.pxd) read with the Python grammar.

Not a Cython grammar: ``mask`` rewrites the Cython-only statements in place, byte for byte, so the Python grammar
reads the rest. ``cdef class C:`` becomes ``class      C:`` and ``cpdef double f(x) nogil:`` becomes
``def          f(x)      :``, with the name at the same offset; every other ``cimport``, ``ctypedef``, ``cdef``
or ``cpdef`` statement (with the indented body of one that opens a block) is blanked. The walker parses the
masked bytes but reads names and text from the original ones, so a block's text is the file's own. Typed
parameters (``int n``) are left alone: the Python grammar recovers inside a parameter list.
"""
from __future__ import annotations

import re

__all__ = ["mask"]

_STATEMENT = re.compile(
    rb"[ \t]*(?:cimport\b|from[ \t]+[\w.]+[ \t]+cimport\b|cp?def\b|ctypedef\b|include[ \t]+['\"]|DEF\b)")
_CLASS = re.compile(rb"cdef[ \t]+(?:(?:public|api|readonly|final)[ \t]+)*class\b")
_FUNCTION = re.compile(rb"cp?def\b[^(\n:=#]*?\b(?P<name>[A-Za-z_]\w*)[ \t]*\(")
_PAIRS = {ord("("): 1, ord("["): 1, ord("{"): 1, ord(")"): -1, ord("]"): -1, ord("}"): -1}


def _statement_end(src: bytes, start: int) -> int:
    """The end of the logical line starting at *start*: its first newline outside brackets (exclusive)."""
    depth = 0
    for pos in range(start, len(src)):
        byte = src[pos]
        if byte == 0x0A and depth <= 0:
            return pos
        depth += _PAIRS.get(byte, 0)
    return len(src)


def _blank(out: bytearray, start: int, end: int) -> None:
    out[start:end] = bytes(b if b in (0x0A, 0x0D) else 0x20 for b in out[start:end])


def _indent(src: bytes, start: int) -> int:
    return len(src[start:]) - len(src[start:].lstrip(b" \t"))


def mask(src: bytes) -> bytes:
    """*src* with its Cython-only statements rewritten for the Python grammar, the same length and line count."""
    out = bytearray(src)
    pos, size = 0, len(src)
    while pos < size:
        line_end = _statement_end(src, pos)
        if not _STATEMENT.match(src, pos):
            pos = line_end + 1
            continue
        code = pos + _indent(src, pos)
        statement = src[code:line_end].split(b"#", 1)[0].rstrip()
        opens_block = statement.endswith(b":")
        cls = _CLASS.match(src, code)
        func = _FUNCTION.match(src, code)
        if opens_block and cls:
            out[code:cls.end()] = b"class".ljust(cls.end() - code)
        elif opens_block and func:
            out[code:func.start("name")] = b"def".ljust(func.start("name") - code)
            params_end = src.rfind(b")", code, line_end) + 1
            if params_end > code:
                _blank(out, params_end, code + len(statement) - 1)  # `nogil`, `except -1`, `with gil` before the colon
        else:
            _blank(out, code, line_end)
            if opens_block:
                # The body of `cdef extern from ...:`, `cdef struct S:`, a `cdef:` block: Cython declarations.
                depth = _indent(src, pos)
                nxt = line_end + 1
                while nxt < size:
                    end = _statement_end(src, nxt)
                    if src[nxt:end].strip() and _indent(src, nxt) <= depth:
                        break
                    _blank(out, nxt, end)
                    nxt = end + 1
                line_end = nxt - 1
        pos = line_end + 1
    return bytes(out)
