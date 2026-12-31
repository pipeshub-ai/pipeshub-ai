"""Cross-language binding facts (CG13): the ends a JNI or pybind11/nanobind binding joins, read per file.

Two modifier words mark a symbol (the edge builder's ``modules/code_graph/bindings.py`` matches them):
``binds:<key>`` on an implementation (a C/C++ ``Java_..`` function, a C++ function a pybind11 module in the same file
registers) and ``bound:<key>`` on a declaration (a Java ``native`` method, a ``.pyi`` stub definition). A pybind11
registration (``m.def("add", &add)``) is a BINDS fact on the module block: its key in ``context``, the C++ target in
``to_name`` (``qualified_prefix`` the class of ``&Pet::bark``), resolved at edge build.

Keys: ``jni:<package>.<Outer$Inner>.<method>`` (plus ``(<simple param types>)`` for a long-form name and, on a
`native`, as a second word); ``py:<module>[.<submodule>][.<Class>].<name>``, where the module is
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

__all__ = ["BINDS_MARK", "BOUND_MARK", "binding_key_of", "jni_demangle", "jni_signature", "mark_bindings"]

BINDS_MARK = "binds:"
BOUND_MARK = "bound:"

_C_FAMILY = ("c", "cpp")
_CALLABLE = ("function", "method")
_PY_DEFS = ("function", "method", "class")
_JAVA_PACKAGE = re.compile(rb"^\s*package\s+([\w.]+)\s*;", re.M)
_COMMENTS = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)
_JAVA_COMMENTS = re.compile(rb"/\*.*?\*/|//[^\n]*", re.S)
# A C++ string literal (kept: a registration's names), or a raw string, character literal or comment (blanked: no
# registration is read in them). A `"//"` in a string is no comment.
_CPP_STRING_OR_COMMENT = re.compile(
    r'"(?:\\.|[^"\\\n])*"|\b(?:u8|[uUL])?R"([^()\\\s]{0,16})\(.*?\)\1"|\'(?:\\.|[^\'\\\n])\'|/\*.*?\*/|//[^\n]*', re.S)
_CPP_STRING = re.compile(r'"(?:\\.|[^"\\\n])*"')
_ANNOTATION_ARGS = re.compile(r"@[\w.]+\s*\([^()]*\)")
_NATIVE = re.compile(r"\bnative\b")
_MODULE = re.compile(r"\b(?:PYBIND11_MODULE|NB_MODULE)\s*\(\s*(\w+)\s*,\s*(\w+)\s*[,)]")
# Each pattern starts at a word boundary and takes a whole run of name characters: a long run of them costs one pass,
# not one per starting character (re holds the GIL while it searches).
_DEF = re.compile(r"\b(\w+)\s*\.\s*def\s*\(\s*\"(\w+)\"\s*,\s*&\s*([\w:]+)")
# `class_<Pet, std::shared_ptr<Pet>>`: one level of nested template arguments (a holder type).
_CLASS = re.compile(r"\bclass_\s*<\s*([\w:]+)(?![\w:])(?:[^<>]|<[^<>]*>)*>\s*\(\s*(\w+)\s*,\s*\"(\w+)\"")
_CHAINED = re.compile(r"\.\s*def(?:_static)?\s*\(\s*\"(\w+)\"\s*,\s*&\s*([\w:]+)")
_SUB = re.compile(r"\b(\w+)\s*=\s*(\w+)\s*\.\s*def_submodule\s*\(\s*\"(\w+)\"")


def binding_key_of(word: str) -> str | None:
    """The key of a ``binds:`` / ``bound:`` modifier word, else None."""
    for mark in (BINDS_MARK, BOUND_MARK):
        if word.startswith(mark):
            return word[len(mark):]
    return None


def _jni_unescape(body: str, separator: str) -> tuple[str | None, int]:
    """A JNI-mangled run up to its `__` (or the end): `_1` `_`, `_2` `;`, `_3` `[`, `_0xxxx` a character, `_` the
    separator. Returns (text or None when malformed, where the run stopped)."""
    out, i = [], 0
    while i < len(body):
        ch = body[i]
        if ch == "_" and body[i + 1:i + 2] == "_":
            if body[i + 2:i + 3] not in ("0", "1", "2"):   # `__1init`: the separator, then `_1`; no signature starts so
                break
            out.append(separator)
            i += 1
            continue
        if ch == "_" and body[i + 1:i + 2] in ("0", "1", "2", "3"):
            esc = body[i + 1]
            if esc == "0":
                code = body[i + 2:i + 6]
                if len(code) != 4 or not all(c in "0123456789abcdefABCDEF" for c in code):
                    return None, i
                out.append(chr(int(code, 16)))
                i += 6
                continue
            out.append({"1": "_", "2": ";", "3": "["}[esc])
            i += 2
            continue
        out.append(separator if ch == "_" else ch)
        i += 1
    try:  # `_0d83d_0de00` is one non-BMP character as a UTF-16 pair; a lone half cannot be stored
        return "".join(out).encode("utf-16", "surrogatepass").decode("utf-16"), i
    except UnicodeError:
        return None, i


def jni_demangle(name: str) -> str | None:
    """`Java_com_ex_1ample_Calc_00024Inner_add__II` -> `com.ex_ample.Calc$Inner.add` (the `__<sig>` overload suffix
    is read by ``jni_signature``)."""
    if not name.startswith("Java_"):
        return None
    key, _ = _jni_unescape(name[5:], ".")
    return key if key and "." in key.strip(".") and not key.startswith(".") and not key.endswith(".") else None


_JNI_PRIMITIVES = {"Z": "boolean", "B": "byte", "C": "char", "S": "short", "I": "int", "J": "long", "F": "float",
                   "D": "double"}


def jni_signature(name: str) -> str | None:
    """The parameter types of a long-form JNI name, as simple names: `..add__Ljava_lang_String_2_3I` ->
    `(String,int[])`; `..add__` -> `()`. None for a short name or a malformed signature."""
    if not name.startswith("Java_"):
        return None
    _, stop = _jni_unescape(name[5:], ".")
    rest = name[5 + stop:]
    if not rest.startswith("__"):
        return None
    descriptor, _ = _jni_unescape(rest[2:], "/")
    if descriptor is None:
        return None
    params, i = [], 0
    while i < len(descriptor):
        dims = 0
        while descriptor[i:i + 1] == "[":
            dims, i = dims + 1, i + 1
        if descriptor[i:i + 1] == "L":
            end = descriptor.find(";", i)
            if end < 0:
                return None
            # `Lcom/ex/Outer$Inner;` -> `Inner`, as the Java source writes it (`Outer.Inner` or `Inner`).
            simple, i = descriptor[i + 1:end].rpartition("/")[2].rpartition("$")[2], end + 1
        elif descriptor[i:i + 1] in _JNI_PRIMITIVES:
            simple, i = _JNI_PRIMITIVES[descriptor[i]], i + 1
        else:
            return None
        params.append(simple + "[]" * dims)
    return f"({','.join(params)})"


_GENERIC_ARGS = re.compile(r"<[^<>]*>")


def _java_signature(head: str) -> str | None:
    """`int open(final String path, int... flags)` -> `(String,int[])`, the form ``jni_signature`` gives. Simple type
    names, as a JNI descriptor's class names are matched by their last segment."""
    if "(" not in head:
        return None
    params = head.split("(", 1)[1].rsplit(")", 1)[0]
    while _GENERIC_ARGS.search(params):
        params = _GENERIC_ARGS.sub("", params)
    out = []
    for param in params.split(","):
        # The last two words are the type and the name: `final`, `@NonNull` before them do not matter.
        words = re.sub(r"\s*\[\s*\]", "[]", param.replace("...", "[]")).split()
        if not words:
            continue
        if len(words) < 2:
            return None
        type_, name = words[-2], words[-1]
        out.append(type_.replace("[]", "").rpartition(".")[2] + "[]" * (type_.count("[]") + name.count("[]")))
    return f"({','.join(out)})"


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
    found = _JAVA_PACKAGE.search(_JAVA_COMMENTS.sub(b" ", src))   # `/* package old; */` is no package
    package = found.group(1).decode() if found else ""
    long_forms: dict[str, list[int]] = {}
    for i, sym in enumerate(parsed.symbols):
        if sym.kind != "method" or not sym.name:
            continue
        # `@SuppressWarnings("x") native int f(...)`: an annotation's arguments come before the parameters.
        text = _ANNOTATION_ARGS.sub(" ", _COMMENTS.sub(" ", sym.text))
        head = text.split("(", 1)[0]
        if not _NATIVE.search(head):
            continue
        # Nested classes are `Outer$Inner` in a JNI name (`_00024`).
        owner = "$".join(sym.parent_chain)
        method = sym.name.rpartition(".")[2]
        key = ".".join(p for p in (package, owner, method) if p)
        _add_word(parsed, i, f"{BOUND_MARK}jni:{key}")
        # A long-form C name (`..open__Ljava_lang_String_2I`) names one overload: its key carries the signature.
        if signature := _java_signature(text.split(")", 1)[0] + ")"):
            long_forms.setdefault(f"{BOUND_MARK}jni:{key}{signature}", []).append(i)
    for word, owners in long_forms.items():
        # `f(a.Foo)` and `f(b.Foo)` both read `(Foo)`: a long-form name cannot tell them apart, so it binds neither.
        if len(owners) == 1:
            _add_word(parsed, owners[0], word)


def _jni_impls(parsed: ParsedFile) -> None:
    for i, sym in enumerate(parsed.symbols):
        if sym.kind != "function" or not (sym.name or "").startswith("Java_") \
                or STATIC in sym.modifiers or DECLARATION in sym.modifiers:
            continue
        key = jni_demangle(sym.name or "")
        if not key:
            continue
        # The short form binds every overload of the name, the long form the one its signature names; a suffix that is
        # no signature (`f__Q`) names none.
        signature = jni_signature(sym.name)
        if signature is None and _jni_unescape(sym.name[5:], ".")[1] < len(sym.name) - 5:
            continue
        _add_word(parsed, i, f"{BINDS_MARK}jni:{key}{signature or ''}")


def _statement_end(code: str, start: int) -> int:
    """Where the statement ends that *start* is inside the first parentheses of (`class_<Pet>(m, "Pet"|`): its
    `;` outside brackets (a lambda's `return x;` is inside its braces), or the close of the block holding it.
    Comments and literal contents are blank in *code*."""
    depth = 1
    for i in range(start, len(code)):
        ch = code[i]
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            if not depth:
                return i
            depth -= 1
        elif ch == ";" and not depth:
            return i
    return len(code)


def _body_end(code: str, start: int) -> int:
    """Where the brace block opening at or after *start* closes (the end of the text when it does not). Comments
    and literal contents are blank in *code*."""
    open_at = code.find("{", start)
    if open_at < 0:
        return len(code)
    depth = 0
    for i in range(open_at, len(code)):
        ch = code[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if not depth:
                return i
    return len(code)


def _pybind(parsed: ParsedFile, src: bytes) -> None:
    if b"PYBIND11_MODULE" not in src and b"NB_MODULE" not in src:
        return
    text = src.decode("utf-8", "replace")
    # A commented-out registration is none: comments become spaces of the same length, so offsets hold.
    code = _CPP_STRING_OR_COMMENT.sub(lambda m: m[0] if m[0][0] == '"' else re.sub(r"[^\n]", " ", m[0]), text)
    # The braces of code alone: `m.doc() = "}";` closes no module.
    braces = _CPP_STRING.sub(lambda m: '"' + " " * (len(m[0]) - 2) + '"', code)
    # Byte offsets of the decoded text: equal for ASCII, which these statements are; a file with other characters
    # before them maps through the encoded prefix.
    ascii_only = text.isascii()

    def at(char_offset: int) -> int:
        return char_offset if ascii_only else len(text[:char_offset].encode("utf-8"))

    registrations: list[tuple[str, str, int]] = []      # (key, C++ target, char offset)
    for found in _MODULE.finditer(code):
        module, var = found.group(1), found.group(2)
        body_start = found.end()
        body_end = _body_end(braces, body_start)   # a later module's `m.def` is that module's
        prefixes = {var: module}
        for sub in _SUB.finditer(code, body_start, body_end):
            if sub.group(2) in prefixes:
                prefixes[sub.group(1)] = f"{prefixes[sub.group(2)]}.{sub.group(3)}"
        chained_ends: set[int] = set()     # where each class-chain registration ends, so `_DEF` skips it
        for cls in _CLASS.finditer(code, body_start, body_end):
            if cls.group(2) not in prefixes:
                continue
            prefix = f"{prefixes[cls.group(2)]}.{cls.group(3)}"
            registrations.append((prefix, cls.group(1), cls.start()))
            end = _statement_end(braces, cls.end())
            chain, chain_braces = code[cls.end():end], braces[cls.end():end]
            depth, scanned = 0, 0      # bracket depth of chain_braces[:scanned], carried so each byte is counted once
            for meth in _CHAINED.finditer(chain):
                # The chain's own `.def` is outside its brackets; one in a lambda body (`m.def`) is the module's.
                segment = chain_braces[scanned:meth.start()]
                depth += sum(map(segment.count, "({[")) - sum(map(segment.count, ")}]"))
                scanned = meth.start()
                if depth == -1:
                    registrations.append((f"{prefix}.{meth.group(1)}", meth.group(2), cls.end() + meth.start()))
                    chained_ends.add(cls.end() + meth.end())
        registrations.extend((f"{prefixes[d.group(1)]}.{d.group(2)}", d.group(3), d.start())
                             for d in _DEF.finditer(code, body_start, body_end)
                             if d.group(1) in prefixes and d.end() not in chained_ends)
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
                    and (qualifier.rpartition("::")[2] in (*sym.parent_chain, sym.name.rpartition(".")[0]) if qualifier
                         else sym.kind != "method"):   # `&add` is no class's `add`
                _add_word(parsed, i, f"{BINDS_MARK}py:{key}")


def _stub_modules(path: str) -> list[str]:
    """`pkg/_core.pyi` -> `_core`, `pkg._core`; `example/sub.pyi` -> `sub`, `example.sub` (a submodule's stub,
    `py:example.sub.<name>`); `pkg/example/__init__.pyi` -> `example`, `pkg.example`. The leaf alone is the module
    of an extension installed in a package; each longer path a submodule's."""
    parts = path.replace("\\", "/").split("/")
    parts[-1] = parts[-1].rsplit(".", 1)[0]
    if parts[-1] == "__init__" and len(parts) > 1:
        parts.pop()
    return [".".join(parts[i:]) for i in range(len(parts) - 1, -1, -1) if parts[i]]


def _pyi(parsed: ParsedFile, path: str) -> None:
    modules = _stub_modules(path)
    for i, sym in enumerate(parsed.symbols):
        if sym.kind in _PY_DEFS and sym.name and not sym.name.startswith("_"):
            name = ".".join((*sym.parent_chain, sym.name.rpartition(".")[2]))
            for module in modules:
                _add_word(parsed, i, f"{BOUND_MARK}py:{module}.{name}")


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
