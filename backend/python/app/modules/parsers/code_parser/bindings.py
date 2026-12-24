"""Cross-language binding facts (CG13): the ends a JNI or pybind11/nanobind binding joins, read per file.

Two modifier words mark a symbol (the edge builder's ``modules/code_graph/bindings.py`` matches them):
``binds:<key>`` on an implementation (a C/C++ ``Java_..`` function, a C++ function a pybind11 module in the same file
registers) and ``bound:<key>`` on a declaration (a Java ``native`` method, a ``.pyi`` stub definition). A pybind11
registration (``m.def("add", &add)``) is a BINDS fact on the module block: its key in ``context``, the C++ target in
``to_name`` (``qualified_prefix`` the class of ``&Pet::bark``), resolved at edge build.

Keys: ``jni:<package>.<Outer$Inner>.<method>``; ``py:<module>[.<submodule>][.<Class>].<name>``, where the module is
the extension module's own name (``PYBIND11_MODULE(_core, m)``: ``_core``, whatever package it is installed in).
"""
from __future__ import annotations

import re

from app.modules.parsers.code_parser.models import (
    DECLARATION,
    STATIC,
    ParsedFile,
    PendingEdgeFact,
    Relation,
)

__all__ = ["BINDS_MARK", "BOUND_MARK", "binding_key_of", "jni_demangle", "mark_bindings"]

BINDS_MARK = "binds:"
BOUND_MARK = "bound:"

_C_FAMILY = ("c", "cpp")
_CALLABLE = ("function", "method")
_PY_DEFS = ("function", "method", "class")
_JAVA_PACKAGE = re.compile(rb"^\s*package\s+([\w.]+)\s*;", re.M)
_COMMENTS = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)
# A C++ string literal (kept) or comment (blanked): a `"//"` in a string is no comment.
_CPP_STRING_OR_COMMENT = re.compile(r'"(?:\\.|[^"\\\n])*"|/\*.*?\*/|//[^\n]*', re.S)
_ANNOTATION_ARGS = re.compile(r"@[\w.]+\s*\([^()]*\)")
_NATIVE = re.compile(r"\bnative\b")
_MODULE = re.compile(r"\b(?:PYBIND11_MODULE|NB_MODULE)\s*\(\s*(\w+)\s*,\s*(\w+)\s*[,)]")
_DEF = re.compile(r"(\w+)\s*\.\s*def\s*\(\s*\"(\w+)\"\s*,\s*&\s*([\w:]+)")
# `class_<Pet, std::shared_ptr<Pet>>`: one level of nested template arguments (a holder type).
_CLASS = re.compile(r"\bclass_\s*<\s*([\w:]+)(?:[^<>]|<[^<>]*>)*>\s*\(\s*(\w+)\s*,\s*\"(\w+)\"")
_CHAINED = re.compile(r"\.\s*def(?:_static)?\s*\(\s*\"(\w+)\"\s*,\s*&\s*([\w:]+)")
_SUB = re.compile(r"(\w+)\s*=\s*(\w+)\s*\.\s*def_submodule\s*\(\s*\"(\w+)\"")
_STATEMENT_END = re.compile(r";")


def binding_key_of(word: str) -> str | None:
    """The key of a ``binds:`` / ``bound:`` modifier word, else None."""
    for mark in (BINDS_MARK, BOUND_MARK):
        if word.startswith(mark):
            return word[len(mark):]
    return None


def jni_demangle(name: str) -> str | None:
    """`Java_com_ex_1ample_Calc_00024Inner_add__II` -> `com.ex_ample.Calc$Inner.add` (JNI short name: the `__<sig>`
    overload suffix is dropped, so every overload binds)."""
    if not name.startswith("Java_"):
        return None
    body, out, i = name[5:], [], 0
    while i < len(body):
        ch = body[i]
        if ch == "_" and body[i + 1:i + 2] == "_":
            break
        if ch == "_" and body[i + 1:i + 2] in ("0", "1", "2", "3"):
            esc = body[i + 1]
            if esc == "0":
                code = body[i + 2:i + 6]
                if len(code) != 4 or not all(c in "0123456789abcdefABCDEF" for c in code):
                    return None
                out.append(chr(int(code, 16)))
                i += 6
                continue
            out.append({"1": "_", "2": ";", "3": "["}[esc])
            i += 2
            continue
        out.append("." if ch == "_" else ch)
        i += 1
    try:  # `_0d83d_0de00` is one non-BMP character as a UTF-16 pair; a lone half cannot be stored
        key = "".join(out).encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeError:
        return None
    return key if "." in key.strip(".") and not key.startswith(".") and not key.endswith(".") else None


def _innermost(parsed: ParsedFile, offset: int) -> int | None:
    best: int | None = None
    for i, sym in enumerate(parsed.symbols):
        if sym.start_byte <= offset < sym.end_byte and (
                best is None or sym.end_byte - sym.start_byte <= parsed.symbols[best].end_byte - parsed.symbols[best].start_byte):
            best = i
    return best


def _add_word(parsed: ParsedFile, i: int, word: str) -> None:
    sym = parsed.symbols[i]
    if word not in sym.modifiers:
        sym.modifiers = (*sym.modifiers, word)


def _java(parsed: ParsedFile, src: bytes) -> None:
    if b"native" not in src:
        return
    found = _JAVA_PACKAGE.search(src)
    package = found.group(1).decode() if found else ""
    for i, sym in enumerate(parsed.symbols):
        if sym.kind != "method" or not sym.name:
            continue
        # `@SuppressWarnings("x") native int f(...)`: an annotation's arguments come before the parameters.
        head = _ANNOTATION_ARGS.sub(" ", _COMMENTS.sub(" ", sym.text)).split("(", 1)[0]
        if not _NATIVE.search(head):
            continue
        # Nested classes are `Outer$Inner` in a JNI name (`_00024`).
        owner = "$".join(sym.parent_chain)
        method = sym.name.rpartition(".")[2]
        key = ".".join(p for p in (package, owner, method) if p)
        _add_word(parsed, i, f"{BOUND_MARK}jni:{key}")


def _jni_impls(parsed: ParsedFile) -> None:
    for i, sym in enumerate(parsed.symbols):
        if sym.kind != "function" or not (sym.name or "").startswith("Java_") \
                or STATIC in sym.modifiers or DECLARATION in sym.modifiers:
            continue
        key = jni_demangle(sym.name or "")
        if key:
            _add_word(parsed, i, f"{BINDS_MARK}jni:{key}")


def _statement(body: str, start: int) -> str:
    end = _STATEMENT_END.search(body, start)
    return body[start:end.start() if end else len(body)]


def _pybind(parsed: ParsedFile, src: bytes) -> None:
    if b"PYBIND11_MODULE" not in src and b"NB_MODULE" not in src:
        return
    text = src.decode("utf-8", "replace")
    # A commented-out registration is none: comments become spaces of the same length, so offsets hold.
    code = _CPP_STRING_OR_COMMENT.sub(lambda m: m[0] if m[0][0] == '"' else re.sub(r"[^\n]", " ", m[0]), text)
    # Byte offsets of the decoded text: equal for ASCII, which these statements are; a file with other characters
    # before them maps through the encoded prefix.
    ascii_only = text.isascii()

    def at(char_offset: int) -> int:
        return char_offset if ascii_only else len(text[:char_offset].encode("utf-8"))

    registrations: list[tuple[str, str, int]] = []      # (key, C++ target, char offset)
    for found in _MODULE.finditer(code):
        module, var = found.group(1), found.group(2)
        body_start = found.end()
        prefixes = {var: module}
        for sub in _SUB.finditer(code, body_start):
            if sub.group(2) in prefixes:
                prefixes[sub.group(1)] = f"{prefixes[sub.group(2)]}.{sub.group(3)}"
        class_spans: list[tuple[int, int]] = []
        for cls in _CLASS.finditer(code, body_start):
            if cls.group(2) not in prefixes:
                continue
            prefix = f"{prefixes[cls.group(2)]}.{cls.group(3)}"
            registrations.append((prefix, cls.group(1), cls.start()))
            chain = _statement(code, cls.end())
            class_spans.append((cls.start(), cls.end() + len(chain)))
            registrations.extend((f"{prefix}.{meth.group(1)}", meth.group(2), cls.end() + meth.start())
                                 for meth in _CHAINED.finditer(chain))
        registrations.extend((f"{prefixes[d.group(1)]}.{d.group(2)}", d.group(3), d.start())
                             for d in _DEF.finditer(code, body_start)
                             if d.group(1) in prefixes and not any(a <= d.start() < b for a, b in class_spans))
    for key, target, offset in dict.fromkeys(registrations):
        qualifier, _, name = target.rpartition("::")
        byte = at(offset)
        parsed.pending.append(PendingEdgeFact(
            relation=Relation.BINDS, to_name=name, line=src.count(b"\n", 0, byte) + 1, byte_offset=byte,
            from_symbol=_innermost(parsed, byte), qualified_prefix=qualifier.rpartition("::")[2] or None,
            context=f"py:{key}"))
        # The target's own block marks it an implementation when it is in this file (what impact steps through).
        # shortcut: a target defined in another file stays unmarked, so impact on it does not step to a `.pyi`
        # declaration's callers (its binding CALLS edges are still walked); mark it at edge build if that shows up.
        for i, sym in enumerate(parsed.symbols):
            if sym.kind in (*_CALLABLE, "class", "struct") and sym.name and DECLARATION not in sym.modifiers \
                    and sym.name.rpartition(".")[2] == name \
                    and (not qualifier or qualifier.rpartition("::")[2] in (*sym.parent_chain, sym.name.rpartition(".")[0])):
                _add_word(parsed, i, f"{BINDS_MARK}py:{key}")


def _stub_module(path: str) -> str:
    """`pkg/_core.pyi` -> `_core`; `pkg/example/__init__.pyi` -> `example`."""
    parts = path.replace("\\", "/").split("/")
    stem = parts[-1].rsplit(".", 1)[0]
    return parts[-2] if stem == "__init__" and len(parts) > 1 else stem


def _pyi(parsed: ParsedFile, path: str) -> None:
    module = _stub_module(path)
    for i, sym in enumerate(parsed.symbols):
        if sym.kind in _PY_DEFS and sym.name and not sym.name.startswith("_"):
            _add_word(parsed, i, f"{BOUND_MARK}py:{module}.{'.'.join((*sym.parent_chain, sym.name.rpartition('.')[2]))}")


def mark_bindings(parsed: ParsedFile, src: bytes, language: str, path: str) -> None:
    """Add the binding words and facts of one parsed file in place. Cheap when the file has none: each reader
    looks for its trigger token first."""
    if language == "java":
        _java(parsed, src)
    elif language in _C_FAMILY:
        if b"Java_" in src:
            _jni_impls(parsed)
        if language == "cpp":
            _pybind(parsed, src)
    elif language == "python" and path.endswith(".pyi"):
        _pyi(parsed, path)
