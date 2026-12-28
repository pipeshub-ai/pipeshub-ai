"""Cython (.pyx/.pxd) read with the Python grammar.

Not a Cython grammar: ``mask`` rewrites the Cython-only syntax in place, byte for byte, so the Python grammar reads
the rest. ``cdef class C:`` becomes ``class      C:``, ``cpdef double f(int n) nogil:`` becomes
``def          f(    n)      :`` (C types before a parameter's name are blanked in every ``def``), and every other
``cimport``, ``ctypedef``, ``cdef``, ``cpdef``, ``include`` or ``DEF`` statement (with the indented body of one that
opens a block) is blanked. ``IF``/``ELIF``/``ELSE`` become ``if``/``elif``/``else``, ``property x:`` a class,
``for i from 0 <= i < n:`` a ``for i in ()``, casts (``<double>x``) and address-of (``&x``) lose their operator,
and C char literals (``c'*'``) their prefix. Names stay at their offsets: the walker parses the masked bytes but
reads names and text from the original ones, so a block's text is the file's own. Function-pointer casts
(``<object (*)(double)>f``) are not masked.
"""
from __future__ import annotations

import re

__all__ = ["mask"]

# An identifier, UTF-8 ones (`Café`) too: a bytes pattern's `\w` is ASCII only.
_ID = rb"(?<![\w\x80-\xff])[A-Za-z_\x80-\xff][\w\x80-\xff]*"
_STATEMENT = re.compile(
    rb"[ \t]*(?:cimport\b|from[ \t]+[\w.]+[ \t]+cimport\b|cp?def\b|ctypedef\b|include[ \t]+['\"]|DEF\b)")
# `[object AObj, type AType]` names the C structs of a public extension type.
_CLASS = re.compile(rb"cdef[ \t]+(?:(?:public|api|readonly|final)[ \t]+)*class\b[ \t]*" + _ID + rb"[ \t]*(?:\([^)]*\)[ \t]*)?(?P<c_names>\[[^\]]*\])?")
# The return type may hold brackets: `cdef int[:] f(`, `cdef np.ndarray[double, ndim=2] f(`.
_FUNCTION = re.compile(rb"cp?def\b(?:[^(\n#:=\[]|\[[^\]\n]*\])*?(?P<name>" + _ID + rb")[ \t]*\(")
_DEF = re.compile(rb"(?:async[ \t]+)?def[ \t]+" + _ID + rb"[ \t]*\(")
_FOR_FROM = re.compile(rb"for[ \t]+\w+[ \t]+(?P<clause>from\b[^:\n]*?)[ \t]*:")
_COMPILE_TIME = re.compile(rb"(?:IF|ELIF|ELSE)\b")
_PROPERTY = re.compile(rb"property[ \t]+\w+[ \t]*:")
# A cast (`<double>x`, `<ndarray[object]>v`, `<char*>p`, `<Foo?>o`) or an address-of, where an operand starts.
_CAST = re.compile(
    rb"<[ \t]*(?:[A-Za-z_][\w.]*[ \t]+)*?[A-Za-z_][\w.]*(?:\[[^\]\n]*\])?[ \t\*]*\??[ \t]*>|&(?=[ \t]*[A-Za-z_(])")
# Words after which an operand starts, so a `<` there opens a cast.
_OPERAND_FOLLOWS = re.compile(
    rb"(?:^|\W)(?:if|elif|while|return|yield|and|or|not|in|is|else|assert|await|lambda|print)$")
# The parameter's name: the last identifier, before an optional `not None` / `or None`. Tried only where an
# identifier starts, not at every byte of a long type before it.
_PARAM_NAME = re.compile(rb"(" + _ID + rb")\s*(?:(?:not|or)\s+None\s*)?$")
_OPEN, _CLOSE = frozenset(b"([{"), frozenset(b")]}")
# A backslash continuation outside strings and comments, with the next line's indentation.
_CONTINUATION = re.compile(rb"\\(\r?\n)[ \t]*")


def _skeleton(src: bytes) -> bytes:
    """*src* with comments and string contents blanked (quotes kept), so brackets, colons and keywords are read
    from code only. A newline inside a string is blanked too, so a statement runs to its literal's closing quote."""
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
                out[i] = 0x20
                if src[i] == 0x5C and i + 1 < size:  # backslash escape; an escaped newline continues the string
                    out[i + 1] = 0x20
                    if src.startswith(b"\r\n", i + 1):
                        out[i + 2] = 0x20
                        i += 1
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
            if code[pos - 1:pos] == b"\\" or code[pos - 2:pos] == b"\\\r":
                continue  # a backslash continuation (the skeleton keeps no backslash of a string or comment)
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


def _rewrite(code: bytes, out: bytearray, start: int, end: int, word: bytes) -> None:
    """``out[start:end]`` becomes *word* and blanks, keeping each backslash continuation in it, so a header continued
    over lines (`cdef public api object \\` + `    f(...):`) stays one logical line."""
    _blank(out, start, end)
    out[start:start + len(word)] = word
    for match in _CONTINUATION.finditer(code, start, end):
        out[match.start()] = 0x5C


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


def _top_level(code: bytes, start: int, end: int, byte: int) -> int:
    """The first *byte* outside brackets in ``code[start:end]``, or -1."""
    depth = 0
    for pos in range(start, end):
        if code[pos] in _OPEN:
            depth += 1
        elif code[pos] in _CLOSE:
            depth -= 1
        elif code[pos] == byte and depth == 0:
            return pos
    return -1


def _untype_parameters(code: bytes, out: bytearray, open_pos: int, close_pos: int) -> None:
    """Blank the C type before each parameter's name (`ndarray[object] arr`, `const char* s`, `object key not None`),
    keeping names, defaults and Python annotations."""
    start = open_pos + 1
    while start < close_pos:
        comma = _top_level(code, start, close_pos, ord(","))
        end = close_pos if comma < 0 else comma
        equals = _top_level(code, start, end, ord("="))
        head_end = end if equals < 0 else equals
        name = _PARAM_NAME.search(code, start, head_end) if _top_level(code, start, head_end, ord(":")) < 0 else None
        if name and code[start:name.start()].strip() not in (b"", b"*", b"**"):
            _blank(out, start, name.start())
            _blank(out, name.end(1), head_end)
        start = end + 1


_C_CHAR = re.compile(rb"(?<![\w.])c(?=['\"])")  # a C char literal, `c'*'`


def _uncast(code: bytes, out: bytearray, start: int, end: int) -> None:
    for match in _C_CHAR.finditer(code, start, end):
        out[match.start()] = 0x20
    for match in _CAST.finditer(code, start, end):
        last = match.start() - 1  # the byte before it, past whitespace: never a copy of the statement so far
        while last >= start and code[last] in b" \t\n\r\x0b\x0c":
            last -= 1
        if last >= start and (code[last:last + 1].isalnum() or code[last] in b"_)]\"'") and not (
                # The longest keyword is 6 bytes. Same as searching the whole prefix only because code[start - 1]
                # is a non-word byte (indentation, a newline or a header's colon), which mask() guarantees.
                _OPERAND_FOLLOWS.search(code, max(start - 1, last - 7, 0), last + 1)):
            continue  # an operand precedes it: a comparison or a bitwise and
        _blank(out, match.start(), match.end())


def mask(src: bytes) -> bytes:
    """*src* with its Cython-only statements rewritten for the Python grammar, the same length and line count."""
    code = _skeleton(src)
    # Headers are matched with continuations read as spaces; the offsets are the same.
    flat = _CONTINUATION.sub(lambda m: b" " * len(m.group()), code)
    out = bytearray(src)
    pos, size = 0, len(src)
    while pos < size:
        line_end = _statement_end(code, pos)
        start = pos + _indent(code, pos)
        if not _STATEMENT.match(code, pos):
            _uncast(code, out, start, line_end)
            if (header := _DEF.match(flat, start)) and (close := _closing(code, header.end() - 1, line_end)) >= 0:
                _untype_parameters(code, out, header.end() - 1, close)
            elif (loop := _FOR_FROM.match(code, start)) and len(loop.group("clause")) >= 5:
                out[loop.start("clause"):loop.end("clause")] = b"in ()".ljust(len(loop.group("clause")))
            elif keyword := _COMPILE_TIME.match(code, start):
                out[start:keyword.end()] = code[start:keyword.end()].lower()
            elif _PROPERTY.match(code, start):
                out[start:start + 8] = b"class   "
            pos = line_end + 1
            continue
        cls = _CLASS.match(flat, start)
        func = _FUNCTION.match(flat, start)
        close = _closing(code, func.end() - 1, line_end) if func else -1
        colon = code.find(b":", close + 1, line_end) if close >= 0 else -1
        if cls and flat[cls.end():line_end].lstrip().startswith(b":"):  # `cdef class C: pass` too
            keyword = flat.index(b"class", start)
            if (cut := _CONTINUATION.search(code, start, keyword)) and cut.start() < start + 5:
                _rewrite(code, out, start, keyword, b"")  # `cdef\` + ` class C:`: no room for `class`, keep its own
            else:
                _rewrite(code, out, start, keyword + 5, b"class")
            if cls.group("c_names"):
                _blank(out, cls.start("c_names"), cls.end("c_names"))
        elif func and colon >= 0:
            _rewrite(code, out, start, func.start("name"), b"def")
            _rewrite(code, out, close + 1, colon, b"")  # `nogil`, `except *`, `noexcept`, `with gil` before the colon
            _untype_parameters(code, out, func.end() - 1, close)
            _uncast(code, out, colon + 1, line_end)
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
