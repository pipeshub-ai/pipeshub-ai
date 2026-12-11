"""Cython (.pyx/.pxd) read with the Python grammar.

Not a Cython grammar: ``mask`` rewrites the Cython-only statements in place, byte for byte, so the Python grammar
reads the rest. ``cdef class C:`` becomes ``class      C:`` and ``cpdef double f(x) nogil:`` becomes
``def          f(x)      :``, with the name at the same offset; every other ``cimport``, ``ctypedef``, ``cdef``,
``cpdef``, ``include`` or ``DEF`` statement (with the indented body of one that opens a block) is blanked. The walker
parses the masked bytes but reads names and text from the original ones, so a block's text is the file's own. Typed
parameters (``int n``) are left alone: the Python grammar recovers inside a parameter list. Compile-time
``IF``/``ELIF``/``ELSE`` blocks are not masked; the Python grammar reads them as errors around their bodies.
"""
from __future__ import annotations

import re

__all__ = ["mask"]

_STATEMENT = re.compile(
    rb"[ \t]*(?:cimport\b|from[ \t]+[\w.]+[ \t]+cimport\b|cp?def\b|ctypedef\b|include[ \t]+['\"]|DEF\b)")
# `[object AObj, type AType]` names the C structs of a public extension type.
_CLASS = re.compile(rb"cdef[ \t]+(?:(?:public|api|readonly|final)[ \t]+)*class\b[ \t]*\w+[ \t]*(?P<c_names>\[[^\]\n]*\])?")
# The return type may hold brackets: `cdef int[:] f(`, `cdef np.ndarray[double, ndim=2] f(`.
_FUNCTION = re.compile(rb"cp?def\b(?:[^(\n#:=\[]|\[[^\]\n]*\])*?\b(?P<name>[A-Za-z_]\w*)[ \t]*\(")
_OPEN, _CLOSE = frozenset(b"([{"), frozenset(b")]}")


def _skeleton(src: bytes) -> bytes:
    """*src* with comments and string contents blanked (quotes and newlines kept), so brackets, colons and
    keywords are read from code only."""
    out = bytearray(src)
    pos, size = 0, len(src)
    while pos < size:
        byte = src[pos]
        if byte == 0x23:  # '#'
            end = src.find(b"\n", pos)
            end = size if end < 0 else end
            out[pos:end] = b" " * (end - pos)
            pos = end
        elif byte in (0x22, 0x27):  # a quote
            quote = src[pos:pos + 3] if src[pos:pos + 3] in (b'"""', b"'''") else src[pos:pos + 1]
            i = pos + len(quote)
            while i < size and not src.startswith(quote, i):
                if src[i] == 0x0A and len(quote) == 1:
                    break  # an unterminated one-line string ends with its line
                if src[i] != 0x0A:
                    out[i] = 0x20
                if src[i] == 0x5C and i + 1 < size and src[i + 1] != 0x0A:  # backslash escape
                    out[i + 1] = 0x20
                    i += 1
                i += 1
            pos = min(size, i + len(quote)) if src.startswith(quote, i) else i
        else:
            pos += 1
    return bytes(out)


def _indent(code: bytes, start: int) -> int:
    end = code.find(b"\n", start)
    line = code[start:len(code) if end < 0 else end]
    return len(line) - len(line.lstrip(b" \t"))


def _statement_end(code: bytes, start: int) -> int:
    """The end of the logical line starting at *start* (exclusive): its first newline outside brackets. A bracket
    still open at a line the next line is not indented past is taken as unbalanced, and the statement ends there."""
    depth, indent, size = 0, _indent(code, start), len(code)
    for pos in range(start, size):
        byte = code[pos]
        if byte == 0x0A:
            if depth <= 0:
                return pos
            nl = code.find(b"\n", pos + 1)
            following = code[pos + 1:size if nl < 0 else nl].lstrip(b" \t")
            if following and following[0] not in _CLOSE and _indent(code, pos + 1) <= indent:
                return pos
        elif byte in _OPEN:
            depth += 1
        elif byte in _CLOSE:
            depth -= 1
    return size


def _blank(out: bytearray, start: int, end: int) -> None:
    out[start:end] = bytes(b if b in (0x0A, 0x0D) else 0x20 for b in out[start:end])


def _closing(code: bytes, open_pos: int, end: int) -> int:
    """The bracket closing the one at *open_pos*, or -1 before *end*."""
    depth = 0
    for pos in range(open_pos, end):
        if code[pos] in _OPEN:
            depth += 1
        elif code[pos] in _CLOSE:
            depth -= 1
            if depth == 0:
                return pos
    return -1


def mask(src: bytes) -> bytes:
    """*src* with its Cython-only statements rewritten for the Python grammar, the same length and line count."""
    code = _skeleton(src)
    out = bytearray(src)
    pos, size = 0, len(src)
    while pos < size:
        line_end = _statement_end(code, pos)
        if not _STATEMENT.match(code, pos):
            pos = line_end + 1
            continue
        start = pos + _indent(code, pos)
        cls = _CLASS.match(code, start)
        func = _FUNCTION.match(code, start)
        close = _closing(code, func.end() - 1, line_end) if func else -1
        colon = code.find(b":", close + 1, line_end) if close >= 0 else -1
        if cls and code[start:line_end].rstrip().endswith(b":"):
            keyword = code.index(b"class", start)
            out[start:keyword + 5] = b"class".ljust(keyword + 5 - start)
            if cls.group("c_names"):
                _blank(out, cls.start("c_names"), cls.end("c_names"))
        elif func and colon >= 0:
            out[start:func.start("name")] = b"def".ljust(func.start("name") - start)
            _blank(out, close + 1, colon)  # `nogil`, `except *`, `noexcept`, `with gil` before the colon
        else:
            _blank(out, start, line_end)
            if code[start:line_end].rstrip().endswith(b":"):
                # The body of `cdef extern from ...:`, `cdef struct S:`, a `cdef:` block: Cython declarations.
                depth = _indent(code, pos)
                nxt = line_end + 1
                while nxt < size:
                    end = _statement_end(code, nxt)
                    if code[nxt:end].strip() and _indent(code, nxt) <= depth:
                        break
                    _blank(out, nxt, end)
                    nxt = end + 1
                line_end = nxt - 1
        pos = line_end + 1
    return bytes(out)
