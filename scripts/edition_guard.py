#!/usr/bin/env python3
"""Keeps this repository edition-neutral: a change adds no edition-only path, import or licence.

Other editions build on this repository through its extension points (see CONTRIBUTING.md, "Extension
points"); their own code lives in their own repositories. A change here therefore fails when it

1. adds a file under an ``ee/`` directory at any depth, or an edition-only build file
   (``Dockerfile.ee``, a workflow named ``*-ee.yml``, a deployment file named ``*.ee.*``), except under one of the
   ``OPEN_EE_ROOTS`` this repository ships (see below);
2. adds an import of an ``ee`` package or directory (Python ``app.ee``; TypeScript ``@/ee/``, ``./ee/``,
   ``../ee/``, or any relative import that resolves under an ``ee/`` directory), except of one of those roots;
3. adds a file to a directory that accepts fixes only (``FROZEN``);
4. adds a proprietary licence marker;
5. names a private edition repository, in an added line or a commit message: both are public once pushed;
6. adds a project-tracking document (a status board, a work log, evidence captures, work-package records, research
   or review notes) under ``docs/agent-harness-v2/``: the project's tracker is kept outside this repository, and
   only reference documents (design, decisions, operation, testing) ship here;
7. leaves an org-admin surface in the tree that ``scripts/edition_guard_admin_allowlist.txt`` does not name: an
   admin-gated route of the harness or the control plane (under ``/agent-harness/admin/``, an operation the API
   reference says only an org admin may call, or an Express route behind ``userAdminCheck``), a workspace settings
   page, or a section of the run policy layer. Controls an organization uses to govern how its people use agents
   stay out of this repository; the allowlist names what it keeps, each with the reason a person needs it.

It warns, without failing, on a commit message or pull-request body that starts with an edition prefix or
carries a session trailer.

Standard library only, so CI and ``scripts/verify.sh`` run it with ``python3 -I`` before any install.

    python3 -I scripts/edition_guard.py --base origin/main      # the commits since the base
    python3 -I scripts/edition_guard.py --worktree              # what is not committed yet
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import posixpath
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

EDITION_PATHS = (
    re.compile(r"(^|/)ee/"),
    re.compile(r"^Dockerfile\.ee$"),
    re.compile(r"^\.github/workflows/.*-ee\.ya?ml$"),
    re.compile(r"^deployment/.*\.ee\."),
)

# The ee/ directories this repository ships: the paid features a licence key turns on (permission sync's readers
# and the licence check), kept in their own named directories so the line between free and paid stays visible.
# A file under one of these, or an import of one, passes rules 1 and 2. Every other ee/ path or import still fails.
OPEN_EE_ROOTS = (
    "backend/python/app/ee/permission_sync/",
    "backend/python/tests/unit/ee/__init__.py",
    "backend/python/tests/unit/ee/permission_sync/",
    "backend/nodejs/apps/src/ee/modules/license/",
    "backend/nodejs/apps/tests/ee/modules/license/",
    # The PipesHub Enterprise License, one copy at the top of each ee/ directory above.
    "backend/python/app/ee/LICENSE",
    "backend/python/tests/unit/ee/LICENSE",
    "backend/nodejs/apps/src/ee/LICENSE",
    "backend/nodejs/apps/tests/ee/LICENSE",
)
# Every ee module or path a line names, each judged on its own: a line passes only when all of them are open.
_PYTHON_EE_TARGET = re.compile(r"\bapp\.ee(?:\.\w+)*")
_SCRIPT_EE_TARGET = re.compile(r"""["']((?:@/|(?:\.{1,2}/)+)ee/[^"']*)["']""")


def _open_ee_path(path: str) -> bool:
    """A directory root admits what is under it; a file root admits that file only."""
    return any(path.startswith(root) if root.endswith("/") else path == root for root in OPEN_EE_ROOTS)


def _open_python_import(text: str) -> bool:
    targets = _PYTHON_EE_TARGET.findall(text)
    return bool(targets) and all(t == "app.ee.permission_sync" or t.startswith("app.ee.permission_sync.") for t in targets)


# Script imports with a relative specifier, resolved against the importing file: one that lands under an ee/ directory
# outside the open roots fails, wherever the importing file is (``from '../billing/x'`` inside an open root included).
_SCRIPT_RELATIVE = re.compile(r"""(?:\bfrom\s+|^\s*import\s+|\b(?:require|import)\(\s*)["'](\.{1,2}/[^"']*)["']""")
PYTHON_ROOT = "backend/python"


def _script_relative_targets(path: str, text: str) -> list[str]:
    return [posixpath.normpath(posixpath.join(posixpath.dirname(path), spec)) for spec in _SCRIPT_RELATIVE.findall(text)]


def _python_module_path(module: str) -> str:
    """The repository path of an absolute module of the Python service (``app.ee.x`` -> ``backend/python/app/ee/x``)."""
    return posixpath.join(PYTHON_ROOT, *module.split("."))


def _python_package_path(path: str, level: int) -> str:
    """The directory a relative import with ``level`` dots starts from, in the file at ``path``."""
    base = posixpath.dirname(path)
    for _ in range(level - 1):
        base = posixpath.dirname(base)
    return base


def _from_targets(module_path: str, names: Sequence[str]) -> list[str]:
    """A ``from`` import loads its module, and each name may be a submodule of it (``from app import ee``). A closed
    module is judged by its names alone, so ``from app.ee import permission_sync`` passes and ``harness`` does not."""
    named = [posixpath.join(module_path, name) for name in names]
    return named if _closed_ee_target(module_path) else [module_path, *named]


def _import_module_targets(path: str, node: ast.Call) -> list[str]:
    """What an ``import_module(name, package)`` call loads, its arguments bound by position or keyword. A relative
    name resolves against a literal package, or ``__package__`` (this file's package); against anything else it is
    unknown, and read as closed."""
    args = _spread_args(node.args)
    bound: dict[str, ast.expr | None] = {
        "name": args[0] if args else None,
        "package": args[1] if len(args) > 1 else None,
    }
    for arg, value in _spread_keywords(node.keywords):
        if arg in bound:
            bound[arg] = value
    name, package = bound["name"], bound["package"]
    module = _literal_name(name)
    if module is None:
        return _built_name_targets(name)
    if not module.startswith("."):
        return [_python_module_path(module)]
    dots = len(module) - len(module.lstrip("."))
    rest = [part for part in module[dots:].split(".") if part]
    if isinstance(package, ast.Name) and package.id == "__package__":
        return [posixpath.join(_python_package_path(path, dots), *rest)]
    if (package_name := _literal_name(package)):
        parts = package_name.split(".")
        return [_python_module_path(".".join([*parts[: len(parts) - (dots - 1)], *rest]))]
    return [posixpath.join(PYTHON_ROOT, "app", "ee")]


def _spread_args(args: Sequence[ast.expr]) -> list[ast.expr]:
    """Arguments or elements with a starred list or tuple literal spread in place, at any depth (``f(*[*["a"]])``)."""
    out: list[ast.expr] = []
    for arg in args:
        if isinstance(arg, ast.Starred) and isinstance(arg.value, (ast.List, ast.Tuple)):
            out.extend(_spread_args(arg.value.elts))
        else:
            out.append(arg)
    return out


def _dict_items(node: ast.Dict) -> list[tuple[str, ast.expr]] | None:
    """A dict literal's entries when every key is a constant string, ``**{...}`` of such dicts merged in; else None."""
    items: list[tuple[str, ast.expr]] = []
    for key, value in zip(node.keys, node.values):
        if key is None:
            inner = _dict_items(value) if isinstance(value, ast.Dict) else None
            if inner is None:
                return None
            items.extend(inner)
        elif (name := _literal_name(key)) is None:
            return None
        else:
            items.append((name, value))
    return items


def _spread_keywords(keywords: Sequence[ast.keyword]) -> list[tuple[str | None, ast.expr]]:
    """Keyword arguments with a ``**{...}`` dict literal of constant keys spread in place (``f(**{"name": "a"})``);
    any other ``**`` keeps a None name."""
    out: list[tuple[str | None, ast.expr]] = []
    for keyword in keywords:
        items = _dict_items(keyword.value) if keyword.arg is None and isinstance(keyword.value, ast.Dict) else None
        out.extend(items if items is not None else [(keyword.arg, keyword.value)])
    return out


def _constant_int(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and type(node.value) is int


def _literal_name(node: ast.expr | None) -> str | None:
    """The value of a name made only of constants: a literal, ``+``, ``%`` and ``*`` of constants, an f-string whose
    parts are constants, ``"...".format(...)``, ``.format_map({...})`` and ``".".join([...])`` of constants, with
    starred lists and ``**`` dicts of constants spread. None for anything else."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        texts = [t for x in (node.left, node.right) if (t := _literal_name(x)) is not None]
        counts = [x.value for x in (node.left, node.right) if _constant_int(x)]
        # shortcut: a repeat longer than any module name is left unread; it could not name one.
        if len(texts) == 1 and len(counts) == 1 and len(texts[0]) * counts[0] <= 4096:
            return texts[0] * counts[0]
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
        left = _literal_name(node.left)
        if left is None:
            return None
        if isinstance(node.op, ast.Add):
            right = _literal_name(node.right)
            return None if right is None else left + right
        if isinstance(node.right, ast.Dict):
            entries = _dict_items(node.right)
            values = {key: _literal_name(value) for key, value in entries or []}
            if entries is None or None in values.values():
                return None
            operand: object = values
        else:
            items = node.right.elts if isinstance(node.right, ast.Tuple) else [node.right]
            args = [_literal_name(v) for v in items]
            if any(a is None for a in args):
                return None
            operand = tuple(args)
        try:
            return left % operand
        except (TypeError, ValueError, KeyError):
            return None
    if isinstance(node, ast.JoinedStr):
        parts = []
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                value = _literal_name(part.value)
                spec = "" if part.format_spec is None else _literal_name(part.format_spec)
                if value is None or spec is None:
                    return None
                convert = {ord("r"): repr, ord("a"): ascii}.get(part.conversion, str)
                try:
                    parts.append(format(convert(value), spec))
                except (TypeError, ValueError):
                    return None
                continue
            text = _literal_name(part)
            if text is None:
                return None
            parts.append(text)
        return "".join(parts)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        owner = _literal_name(node.func.value)
        if owner is None:
            return None
        if node.func.attr == "format":
            args = [_literal_name(a) for a in _spread_args(node.args)]
            kwargs = {key: _literal_name(value) for key, value in _spread_keywords(node.keywords)}
            if None in kwargs or any(v is None for v in (*args, *kwargs.values())):
                return None
            try:
                return owner.format(*args, **kwargs)
            except (IndexError, KeyError, ValueError):
                return None
        args = _spread_args(node.args)
        if node.func.attr == "format_map" and len(args) == 1 and isinstance(args[0], ast.Dict) and not node.keywords:
            entries = _dict_items(args[0])
            values = {key: _literal_name(value) for key, value in entries or []}
            if entries is None or None in values.values():
                return None
            try:
                return owner.format_map(values)
            except (IndexError, KeyError, ValueError):
                return None
        if node.keywords:
            return None
        if node.func.attr == "join" and len(args) == 1 and isinstance(args[0], (ast.List, ast.Tuple)):
            items = [_literal_name(a) for a in _spread_args(args[0].elts)]
            return None if any(i is None for i in items) else owner.join(items)
    return None


def _leading_text(node: ast.expr | None) -> str:
    """The constant text a built-up name starts with: ``"app.ee." + x`` and ``f"app.ee.{x}"`` give ``app.ee.``."""
    if (whole := _literal_name(node)) is not None:
        return whole
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _leading_text(node.left)
        return left + _leading_text(node.right) if _literal_name(node.left) is not None else left
    if isinstance(node, ast.JoinedStr):
        text = ""
        for part in node.values:
            if (piece := _literal_name(ast.JoinedStr(values=[part]))) is None:
                break
            text += piece
        return text
    return ""


def _built_name_targets(name: ast.expr | None) -> list[str]:
    """A module name built at run time: closed when its constant start names an ee package (``"app.ee." + x``).
    shortcut: a name with no constant start (a variable) cannot be judged here and passes; reviewers catch those."""
    lead = _leading_text(name)
    return [_python_module_path(lead.rstrip("."))] if lead == "app.ee" or lead.startswith("app.ee.") else []


def _dunder_package(path: str, scope: ast.expr | None) -> str | None:
    """The package directory a relative ``__import__`` resolves against: this file's for ``globals()``, the literal
    ``__package__`` of a dict of constants, else unknown (None)."""
    if isinstance(scope, ast.Call) and isinstance(scope.func, ast.Name) and scope.func.id == "globals":
        return posixpath.dirname(path)
    entries = dict(_dict_items(scope) or []) if isinstance(scope, ast.Dict) else {}
    package = _literal_name(entries.get("__package__"))
    return _python_module_path(package) if package else None


def _dunder_import_targets(path: str, node: ast.Call) -> list[str]:
    """``__import__(name, globals, locals, fromlist, level)``: the module and each ``fromlist`` name under it, which it
    also loads. A positive constant ``level`` resolves against the package ``globals`` gives, like a ``from .``
    import; any other level, or an unknown package, is read as closed."""
    args = _spread_args(node.args)
    keywords = dict(_spread_keywords(node.keywords))

    def bound(index: int, keyword: str) -> ast.expr | None:
        return args[index] if len(args) > index else keywords.get(keyword)

    name, level, fromlist = bound(0, "name"), bound(4, "level"), bound(3, "fromlist")
    module = _literal_name(name)
    if module is None:
        return _built_name_targets(name)
    elements = _spread_args(fromlist.elts) if isinstance(fromlist, (ast.List, ast.Tuple)) else []
    names = [n for e in elements if (n := _literal_name(e))]
    parts = [part for part in module.split(".") if part]

    def targets(module_path: str) -> list[str]:
        return _from_targets(module_path, names) if names else [module_path]

    if level is None or (isinstance(level, ast.Constant) and level.value == 0):
        return targets(_python_module_path(module))
    base = _dunder_package(path, bound(1, "globals"))
    if base is None or not (isinstance(level, ast.Constant) and type(level.value) is int and level.value > 0):
        return [posixpath.join(PYTHON_ROOT, "app", "ee")]
    for _ in range(level.value - 1):
        base = posixpath.dirname(base)
    return targets(posixpath.join(base, *parts))


def _python_import_targets(path: str, node: ast.AST) -> list[str]:
    """The repository paths one import statement, or ``import_module`` call, loads."""
    if isinstance(node, ast.Import):
        return [_python_module_path(alias.name) for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        names = [alias.name for alias in node.names]
        if not node.level:
            return _from_targets(_python_module_path(node.module or ""), names)
        base = _python_package_path(path, node.level)
        return _from_targets(posixpath.join(base, *node.module.split(".")) if node.module else base, names)
    if isinstance(node, ast.Call):
        func = node.func
        called = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if called == "import_module":
            return _import_module_targets(path, node)
        if called == "__import__":
            return _dunder_import_targets(path, node)
        return []
    return []


def _closed_python_imports(path: str, source: str | None) -> list[tuple[int, int]] | None:
    """The line spans of the statements in ``source`` that import a closed ee package, or ``None`` when it cannot be
    parsed. Parsed, so a second statement on a line, a continued line and a parenthesised list are all read."""
    if source is None:
        return None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    return [
        (node.lineno, node.end_lineno or node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Call))
        and any(_closed_ee_target(t) for t in _python_import_targets(path, node))
    ]


def _reader_from_diff(lines: Sequence["AddedLine"]) -> Callable[[str], str | None]:
    """For a diff alone (no tree to read): a file whose added lines are all of it, numbered from 1 without a gap."""
    by_path: dict[str, list[AddedLine]] = {}
    for line in lines:
        by_path.setdefault(line.path, []).append(line)

    def read(path: str) -> str | None:
        added = by_path.get(path, [])
        whole = [line.number for line in added] == list(range(1, len(added) + 1))
        return "\n".join(line.text for line in added) + "\n" if added and whole else None

    return read


def _closed_ee_target(target: str) -> bool:
    """A resolved import target under an ee/ directory that no open root admits (as a directory, a Python module file
    or a script file: a script specifier leaves out its extension)."""
    stem = target.rstrip("/")
    return bool(EDITION_PATHS[0].search(stem + "/")) and not (
        _open_ee_path(stem + "/")
        or _open_ee_path(stem + ".py")
        or any(_open_ee_path(stem + ext) for ext in SCRIPT_SOURCES)
    )


def _open_script_import(path: str, text: str) -> bool:
    """Relative specifiers are resolved against the importing file; an alias (``@/ee/``) never names an open root."""
    targets = _SCRIPT_EE_TARGET.findall(text)
    return bool(targets) and all(
        not spec.startswith("@/")
        and not _closed_ee_target(posixpath.normpath(posixpath.join(posixpath.dirname(path), spec)))
        for spec in targets
    )


# Limit, on purpose: the guard catches mistakes and constant tricks (any layout, brackets, comments, escapes, joins
# and formats of constants). A name computed from run-time values cannot be read without running the code; review
# catches that, not this script.
# A script import over the whole file: the specifier may sit on a later line, inside extra brackets, after a comment,
# or be built from constant strings with ``+`` or a template whose substitutions are constants.
_SCRIPT_IMPORT_KEYWORD = re.compile(r"\b(?:from|import|require)\b")
_SCRIPT_GAP = re.compile(r"(?:\s|/\*.*?\*/|//[^\n]*(?:\n|$))*", re.S)


_SIMPLE_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v"}
_LEGACY_OCTAL = re.compile(r"[0-3][0-7]{0,2}|[4-7][0-7]?")
_LINE_CONTINUATION = re.compile("\r\n|[\n\r  ]")


def _script_escape(source: str, i: int) -> tuple[str, int]:
    """The text a JavaScript escape at ``source[i]`` (a backslash) stands for, and where it ends: ``\\xHH``,
    ``\\uHHHH``, ``\\u{H…}``, a legacy octal (``\\056``, ``\\0``), a line continuation (nothing) and the one-letter
    escapes; anything else is the next character itself."""
    nxt = source[i + 1]
    if (octal := _LEGACY_OCTAL.match(source, i + 1)):
        return chr(int(octal.group(), 8)), octal.end()
    if (newline := _LINE_CONTINUATION.match(source, i + 1)):
        return "", newline.end()
    hexes = None
    if nxt == "x":
        hexes, end = source[i + 2 : i + 4], i + 4
    elif nxt == "u" and source.startswith("{", i + 2):
        close = source.find("}", i + 3)
        hexes, end = (source[i + 3 : close], close + 1) if close != -1 else (None, i + 2)
    elif nxt == "u":
        hexes, end = source[i + 2 : i + 6], i + 6
    if hexes is not None:
        try:
            return chr(int(hexes, 16)), end
        except ValueError:
            return nxt, i + 2
    return _SIMPLE_ESCAPES.get(nxt, nxt), i + 2


def _gap(source: str, i: int) -> int:
    return _SCRIPT_GAP.match(source, i).end()


def _script_args(source: str, i: int) -> tuple[list[str | list[str]], int] | None:
    """The arguments of a call at ``source[i]`` (an opening parenthesis), each a constant string or a constant array,
    and where the call ends. None when any argument is something else."""
    if not source.startswith("(", i):
        return None
    args: list[str | list[str]] = []
    i = _gap(source, i + 1)
    while i < len(source) and source[i] != ")":
        found = _script_constant(source, i) or _script_array(source, i)
        if found is None:
            return None
        arg, i = found
        args.append(arg)
        if i < len(source) and source[i] == ",":
            i = _gap(source, i + 1)
        elif i < len(source) and source[i] != ")":
            return None
    return (args, _gap(source, i + 1)) if i < len(source) else None


def _script_array(source: str, i: int) -> tuple[list[str], int] | None:
    """A constant array at ``source[i]`` (an opening bracket): its items, with ``...`` of a constant array or string
    spread in, and any ``.concat(...)`` of constants after it. None when any item is something else."""
    if not source.startswith("[", i):
        return None
    items: list[str] = []
    i = _gap(source, i + 1)
    while i < len(source) and source[i] != "]":
        spread = source.startswith("...", i)
        if spread:
            i = _gap(source, i + 3)
        found = _script_constant(source, i) or (_script_array(source, i) if spread else None)
        if found is None:
            return None
        item, i = found
        items.extend(item) if spread else items.append(item)
        if i < len(source) and source[i] == ",":
            i = _gap(source, i + 1)
        elif i < len(source) and source[i] != "]":
            return None
    if i >= len(source):
        return None
    i = _gap(source, i + 1)
    while source.startswith(".concat", i):
        found = _script_args(source, _gap(source, i + len(".concat")))
        if found is None:
            return None
        args, i = found
        for arg in args:
            items.extend(arg) if isinstance(arg, list) else items.append(arg)
    return items, i


def _script_joined(source: str, i: int) -> tuple[str, int] | None:
    """``['a', 'b'].join('')`` of a constant array at ``source[i]`` (an opening bracket): its value and where it
    ends."""
    found = _script_array(source, i)
    if found is None:
        return None
    items, i = found
    if not source.startswith(".join", i):
        return None
    called = _script_args(source, _gap(source, i + len(".join")))
    if called is None:
        return None
    args, i = called
    if len(args) > 1 or (args and not isinstance(args[0], str)):
        return None
    return (args[0] if args else ",").join(items), i


def _script_string(source: str, i: int) -> tuple[str, int] | None:
    """A quoted or template string of constants at ``source[i]`` (its quote): its value and where it ends."""
    quote, i, value = source[i], i + 1, ""
    while i < len(source) and source[i] != quote:
        if source[i] == "\\" and i + 1 < len(source):
            char, i = _script_escape(source, i)
            value += char
        elif quote == "`" and source.startswith("${", i):
            inner = _script_constant(source, i + 2)
            if inner is None:
                return None
            text, i = inner
            if i >= len(source) or source[i] != "}":
                return None
            value, i = value + text, i + 1
        else:
            value, i = value + source[i], i + 1
    return (value, _gap(source, i + 1)) if i < len(source) else None


def _script_term(source: str, i: int) -> tuple[str, int] | None:
    """One operand of a constant expression: a string, a template, a joined array, or a bracketed expression, with
    any ``.concat(...)`` of constants after it."""
    i = _gap(source, i)
    if i >= len(source):
        return None
    if source[i] == "(":
        inner = _script_constant(source, i + 1)
        if inner is None:
            return None
        value, i = inner
        if i >= len(source) or source[i] != ")":
            return value, i  # a call's own parenthesis (``require('x', options)``): the first argument is the name
        i = _gap(source, i + 1)
    elif source[i] == "[":
        found = _script_joined(source, i)
        if found is None:
            return None
        value, i = found
    elif source[i] in "'\"`":
        found = _script_string(source, i)
        if found is None:
            return None
        value, i = found
    else:
        return None
    while source.startswith(".concat", i):
        called = _script_args(source, _gap(source, i + len(".concat")))
        if called is None or not all(isinstance(arg, str) for arg in called[0]):
            return None
        value, i = value + "".join(called[0]), called[1]
    return value, i


def _script_constant(source: str, i: int) -> tuple[str, int] | None:
    """A constant string expression at ``source[i:]``: strings, templates whose substitutions are constants, joined
    arrays and ``.concat`` of constants, joined by ``+`` in any number of brackets. Returns its value and where it ends,
    or None when any piece is not a constant."""
    value = ""
    while True:
        found = _script_term(source, i)
        if found is None:
            return None
        piece, i = found
        value += piece
        if i < len(source) and source[i] == "+":
            i += 1
            continue
        return value, i


def _closed_script_imports(path: str, source: str | None) -> list[tuple[int, int]] | None:
    """The (first, last) line of every script import in ``source`` that names a closed ee/ target: an ``@/ee/`` alias,
    or a relative specifier that resolves under an ee/ directory no open root admits. None when there is no source."""
    if source is None:
        return None
    spans = []
    for match in _SCRIPT_IMPORT_KEYWORD.finditer(source):
        found = _script_constant(source, match.end())
        if found is None:
            continue
        spec, stop = found
        if spec.startswith("@/"):
            closed = spec.startswith("@/ee/")
        elif spec.startswith(("./", "../")):
            closed = _closed_ee_target(posixpath.normpath(posixpath.join(posixpath.dirname(path), spec)))
        else:
            closed = False
        if closed:
            spans.append((source.count("\n", 0, match.start()) + 1, source.count("\n", 0, stop) + 1))
    return spans

PYTHON_SOURCES = (".py", ".pyi")
SCRIPT_SOURCES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
PYTHON_IMPORTS = (
    re.compile(r"^\s*(?:from|import)\s+app\.ee(?:\.|\s|$)"),
    re.compile(r"""import_module\(\s*["']app\.ee(?:\.|["'])"""),
)
_EE_SPECIFIER = r"""["'](?:@/ee/|(?:\.{1,2}/)+ee/)"""
SCRIPT_IMPORTS = (
    re.compile(rf"\bfrom\s+{_EE_SPECIFIER}"),
    re.compile(rf"^\s*import\s+{_EE_SPECIFIER}"),
    re.compile(rf"\b(?:require|import)\(\s*{_EE_SPECIFIER}"),
)

# These directories accept fixes to what is there, never a new file.
FROZEN = (
    "backend/python/tests/evals/**",
    "backend/python/app/agent_loop_lib/eval/**",
    "backend/python/app/agents/agent_loop/evals/**",
    ".github/workflows/*eval*.yml",
    ".github/workflows/*eval*.yaml",
)

# The harness's project tracker and its review notes live outside this repository; these paths held them once and
# must not come back.
_V2 = r"^docs/agent-harness-v2/"
TRACKER_PATHS = (
    re.compile(_V2 + r"(STATUS|REMAINING|NEXT-PHASE|REPORT|REVIEW|PROJECT-PLAN|research)\.md$"),
    re.compile(_V2 + r"(SECURITY-PROGRAM|TESTING-GUIDE)\.md$"),
    re.compile(_V2 + r"(history|notes|research|pr|ui-revamp|classic-jobs|security)/"),
    re.compile(_V2 + r"impl/(?!tool-effects\.md$|mocks/)"),
    re.compile(r"^docs/agent-harness-pending-work\.md$"),
    re.compile(r"^docs/test-plan/wp/"),
    re.compile(r"^docs/test-plan/07-work-packages\.md$"),
    re.compile(r"^docs/agent-harness-design-review\.md$"),
)

# Split so this file does not carry the marker it looks for.
LICENCE_MARKER = "LicenseRef-" + "PipesHub-Proprietary"
# What puts a file in an open ee/ root under the Enterprise License: its header, within the first lines.
ENTERPRISE_HEADER = "Licensed under the PipesHub Enterprise License."
HEADER_LINES = 8

# Built from parts so this file does not carry the name it looks for.
PRIVATE_REPOSITORY = re.compile(r"(?i)\bpipeshub-?ai" + r"-ee\b")

# Rule 7: the org-admin surfaces this repository keeps, and where each kind is read from.
ADMIN_ALLOWLIST = "scripts/edition_guard_admin_allowlist.txt"
OPENAPI = "backend/nodejs/apps/src/modules/api-docs/pipeshub-openapi.yaml"
POLICY_LAYER = "contracts/harness/core/policy/policy-layer.schema.json"
ADMIN_API = ("/agent-harness/", "/control-plane/")
ADMIN_PATH = "/agent-harness/admin/"
ADMIN_ONLY = re.compile(r"(?i)\b(?:org admins only|not an org admin|admins only)\b")
ADMIN_SOURCES = ("backend/nodejs/apps/src/modules/agent-harness/", "backend/nodejs/apps/src/modules/control-plane/")
ADMIN_CHECKED_ROUTE = re.compile(
    r"router\.(get|put|post|patch|delete)\(\s*(['\"`])([^'\"`]+)\2((?:(?!router\.)[\s\S]){0,600}?)\buserAdminCheck\b"
)
WORKSPACE_PAGE = re.compile(r"^frontend/app/\(main\)/(?:@sidebar/)?workspace/(.+)/page\.tsx$")
# Members of a layer that hold no policy of their own: its version, its scope and its edit history.
LAYER_STRUCTURE = frozenset({"schemaVersion", "scope", "updated", "lockedBy"})
SURFACE_KINDS = ("route", "page", "section")

MESSAGE_PREFIX = re.compile(r"^\s*(?:ee:|EE-)")
SESSION_TRAILER = re.compile(r"^Claude-Session:", re.M)


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class AddedLine:
    path: str
    number: int
    text: str


def added_lines(diff: str) -> list[AddedLine]:
    """The lines a unified diff (``git diff -U0``) adds, with the file and line number each lands at."""
    out: list[AddedLine] = []
    path: str | None = None
    number = 0
    for line in diff.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            path = None if target == "/dev/null" else target.removeprefix("b/")
        elif line.startswith("@@"):
            hunk = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", line)
            number = int(hunk.group(1)) if hunk else 0
        elif line.startswith("+") and path is not None:
            out.append(AddedLine(path, number, line[1:]))
            number += 1
    return out


def _frozen(path: str) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in FROZEN)


def check(
    added_paths: Sequence[str], diff: str, messages: Sequence[str] = (), read: Callable[[str], str | None] | None = None
) -> Report:
    """``read`` gives a changed file's whole new content, so Python imports are parsed; without it, a file whose
    added lines are all of it is read from the diff, and any other falls back to reading line by line."""
    report = Report()
    lines = added_lines(diff)
    read = read or _reader_from_diff(lines)
    added_at: dict[str, set[int]] = {}
    for line in lines:
        added_at.setdefault(line.path, set()).add(line.number)
    # Per parsed Python file: the line each closed import statement this diff adds or changes is reported at (its
    # first added line); None for a file that could not be parsed.
    parsed: dict[str, set[int] | None] = {}
    for path in (p for p in added_at if p.endswith(PYTHON_SOURCES)):
        spans = _closed_python_imports(path, read(path))
        parsed[path] = None if spans is None else {
            min(hit) for start, end in spans if (hit := added_at[path] & set(range(start, end + 1)))
        }
    # Script files read whole too, so a specifier on the line after ``require(`` is still judged.
    for path in (p for p in added_at if p.endswith(SCRIPT_SOURCES)):
        spans = _closed_script_imports(path, read(path))
        parsed[path] = None if spans is None else {
            min(hit) for start, end in spans if (hit := added_at[path] & set(range(start, end + 1)))
        }
    # Every file the diff changes, including one it only deletes lines from, read as it now stands.
    changed = set(added_at) | {m.group(1) for m in re.finditer(r"^\+\+\+ b/(.+)$", diff, re.M)}
    for path in sorted(changed):
        if posixpath.basename(path) == "LICENSE":
            continue
        source = read(path)
        if source is None:
            continue
        headed = ENTERPRISE_HEADER in "\n".join(source.splitlines()[:HEADER_LINES])
        if _open_ee_path(path) and not headed:
            report.errors.append(
                f"{path}: a file in an ee/ directory needs the PipesHub Enterprise License header in its first"
                f" {HEADER_LINES} lines"
            )
        elif headed and not _open_ee_path(path):
            report.errors.append(
                f"{path}: the PipesHub Enterprise License header belongs only to files in the ee/ directories the"
                " guard admits; this file is Apache-2.0"
            )
    for path in added_paths:
        if any(pattern.search(path) for pattern in EDITION_PATHS) and not _open_ee_path(path):
            report.errors.append(f"{path}: an edition-only path; it belongs in that edition's repository")
        if _frozen(path):
            report.errors.append(f"{path}: a new file in a directory that accepts fixes only")
        if any(pattern.search(path) for pattern in TRACKER_PATHS):
            report.errors.append(f"{path}: a project-tracking document; the tracker is kept outside this repository")
    for line in lines:
        where = f"{line.path}:{line.number}"
        closed = parsed.get(line.path)
        if closed is not None:
            python_import = line.number in closed
        else:  # unparsable: the line alone
            python_import = any(p.search(line.text) for p in PYTHON_IMPORTS) and not _open_python_import(line.text)
        if line.path.endswith(SCRIPT_SOURCES) and closed is not None:
            script_import = line.number in closed
        else:  # no whole file to read: the line alone
            script_import = any(_closed_ee_target(t) for t in _script_relative_targets(line.path, line.text)) or (
                any(p.search(line.text) for p in SCRIPT_IMPORTS) and not _open_script_import(line.path, line.text)
            )
        if line.path.endswith(PYTHON_SOURCES) and python_import:
            report.errors.append(f"{where}: imports an edition package; use an extension point instead")
        if line.path.endswith(SCRIPT_SOURCES) and script_import:
            report.errors.append(f"{where}: imports an edition directory; use an extension point instead")
        if LICENCE_MARKER in line.text:
            report.errors.append(
                f"{where}: a proprietary licence marker; code here is Apache-2.0, or under the Enterprise License in an"
                " ee/ directory's LICENSE"
            )
        if PRIVATE_REPOSITORY.search(line.text):
            report.errors.append(f"{where}: names a private repository; say \"the enterprise edition\" instead")
    for message in messages:
        subject = message.strip().splitlines()[0] if message.strip() else ""
        if PRIVATE_REPOSITORY.search(message):
            report.errors.append(f"message {subject!r}: names a private repository")
        if MESSAGE_PREFIX.match(subject):
            report.warnings.append(f"message {subject!r}: starts with an edition prefix")
        if SESSION_TRAILER.search(message):
            report.warnings.append(f"message {subject!r}: carries a session trailer")
    return report


def openapi_admin_routes(text: str) -> set[str]:
    """``route <METHOD> <path>`` for each admin-gated operation of the harness and the control plane in the API
    reference: every one under ``/agent-harness/admin/``, and any other whose text says only an org admin may call it."""
    routes: set[str] = set()
    in_paths, path, method, body = False, None, None, []

    def flush() -> None:
        if path is None or method is None or not path.startswith(ADMIN_API):
            return
        if path.startswith(ADMIN_PATH) or ADMIN_ONLY.search("\n".join(body)):
            routes.add(f"route {method.upper()} {path}")

    for line in text.splitlines():
        if re.match(r"^\S", line):
            if in_paths:
                flush()
                path = method = None
            in_paths = line.startswith("paths:")
            continue
        if not in_paths:
            continue
        if match := re.match(r"^  (/\S*):\s*$", line):
            flush()
            path, method, body = match.group(1), None, []
        elif match := re.match(r"^    (get|put|post|patch|delete):\s*$", line):
            flush()
            method, body = match.group(1), []
        else:
            body.append(line)
    if in_paths:
        flush()
    return routes


def source_admin_routes(path: str, text: str) -> set[str]:
    """``<METHOD> <path>`` of each Express route a harness or control-plane file puts behind ``userAdminCheck``, the
    path as the router sees it (``:id`` written ``{id}``, as the API reference writes it)."""
    if not path.startswith(ADMIN_SOURCES) or not path.endswith(SCRIPT_SOURCES):
        return set()
    return {
        f"{match.group(1).upper()} {re.sub(r':([A-Za-z_]\w*)', r'{\1}', match.group(3))}"
        for match in ADMIN_CHECKED_ROUTE.finditer(text)
    }


def layer_sections(text: str) -> set[str]:
    """``section <name>`` for each policy section the run policy layer's schema holds."""
    import json

    properties = json.loads(text).get("properties", {})
    return {f"section {name}" for name in properties if name not in LAYER_STRUCTURE}


def workspace_pages(paths: Sequence[str]) -> set[str]:
    """``page <dir>`` for each workspace settings page, in the main tree or the sidebar's."""
    return {f"page {match.group(1)}" for p in paths if (match := WORKSPACE_PAGE.match(p))}


def parse_allowlist(text: str) -> tuple[dict[str, str], list[str]]:
    """The allowlist's entries (``<kind> <name> -- <reason>``) by surface, and its malformed lines."""
    entries: dict[str, str] = {}
    malformed: list[str] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        surface, _, reason = line.partition(" -- ")
        kind = surface.split(" ", 1)[0]
        if kind not in SURFACE_KINDS or " " not in surface or not reason.strip():
            malformed.append(f"{ADMIN_ALLOWLIST}:{number}: not `<{'|'.join(SURFACE_KINDS)}> <name> -- <reason>`")
            continue
        entries[surface.strip()] = reason.strip()
    return entries, malformed


def check_admin_surfaces(paths: Sequence[str], read: Callable[[str], str | None]) -> Report:
    """Rule 7 over a tree: ``paths`` its files, ``read`` a file's text (None when absent)."""
    report = Report()
    allowlist = read(ADMIN_ALLOWLIST)
    if allowlist is None:
        report.errors.append(f"{ADMIN_ALLOWLIST}: missing; it names the org-admin surfaces this repository keeps")
        return report
    allowed, malformed = parse_allowlist(allowlist)
    report.errors.extend(malformed)
    surfaces = workspace_pages(paths)
    if (openapi := read(OPENAPI)) is not None:
        surfaces |= openapi_admin_routes(openapi)
    if (layer := read(POLICY_LAYER)) is not None:
        surfaces |= layer_sections(layer)
    for surface in sorted(surfaces - set(allowed)):
        report.errors.append(
            f"{surface}: an org-admin surface the allowlist does not name; org-wide controls stay out of this "
            f"repository (name it in {ADMIN_ALLOWLIST} only with the reason a person needs it)"
        )
    allowed_routes = [entry.split(" ", 1)[1] for entry in allowed if entry.startswith("route ")]
    for path in paths:
        if not path.startswith(ADMIN_SOURCES):
            continue
        for route in sorted(source_admin_routes(path, read(path) or "")):
            method, route_path = route.split(" ", 1)
            if not any(a.startswith(f"{method} ") and a.endswith(route_path) for a in allowed_routes):
                report.errors.append(
                    f"{path}: {route} is admin-only and the allowlist names no such route; org-wide controls stay out "
                    f"of this repository"
                )
    for surface in sorted(set(allowed) - surfaces):
        report.warnings.append(f"{ADMIN_ALLOWLIST}: names {surface}, which this tree does not have")
    return report


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO, check=True, capture_output=True, text=True).stdout


def _untracked() -> list[str]:
    return [p for p in _git("ls-files", "--others", "--exclude-standard").splitlines() if p]


def _untracked_diff(paths: list[str]) -> str:
    """An untracked file as a diff that adds every line of it."""
    parts: list[str] = []
    for path in paths:
        try:
            text = (REPO / path).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        lines = text.splitlines()
        parts.append(f"+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines))
    return "".join(parts)


def collect(base: str | None, worktree: bool) -> tuple[list[str], str, list[str]]:
    if worktree:
        untracked = _untracked()
        added = [p for p in _git("diff", "HEAD", "--name-only", "--no-renames", "--diff-filter=A").splitlines() if p]
        diff = _git("diff", "HEAD", "-U0", "--no-color", "--no-renames", "--diff-filter=AM")
        return [*added, *untracked], diff + _untracked_diff(untracked), []
    assert base is not None
    span = f"{base}...HEAD"
    added = [p for p in _git("diff", span, "--name-only", "--no-renames", "--diff-filter=A").splitlines() if p]
    diff = _git("diff", span, "-U0", "--no-color", "--no-renames", "--diff-filter=AM")
    messages = [m for m in _git("log", "--format=%B%x00", f"{base}..HEAD").split("\x00") if m.strip()]
    return added, diff, messages


def tree(worktree: bool) -> tuple[list[str], Callable[[str], str | None]]:
    """The files of the tree the check reads (the working tree, else the commit at ``HEAD``) and how to read one."""
    if worktree:
        files = [p for p in _git("ls-files", "--cached", "--others", "--exclude-standard").splitlines() if p]

        def read_file(path: str) -> str | None:
            try:
                return (REPO / path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None

        return files, read_file
    files = [p for p in _git("ls-tree", "-r", "--name-only", "HEAD").splitlines() if p]

    def read_blob(path: str) -> str | None:
        shown = subprocess.run(["git", "show", f"HEAD:{path}"], cwd=REPO, capture_output=True, text=True)
        return shown.stdout if shown.returncode == 0 else None

    return files, read_blob


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--base", help="check the commits since this ref (a pull request's base)")
    where.add_argument("--worktree", action="store_true", help="check what is not committed yet")
    parser.add_argument("--pr-body", type=Path, help="a file holding the pull request's body, to warn on")
    args = parser.parse_args(argv)
    added, diff, messages = collect(args.base, args.worktree)
    if args.pr_body is not None and args.pr_body.is_file():
        messages.append(args.pr_body.read_text(encoding="utf-8"))
    files, read = tree(args.worktree)
    report = check(added, diff, messages, read)
    surfaces = check_admin_surfaces(files, read)
    report.errors.extend(surfaces.errors)
    report.warnings.extend(surfaces.warnings)
    for warning in report.warnings:
        print(f"warning: {warning}")
    for error in report.errors:
        print(f"error: {error}")
    if report.errors:
        print(f"edition guard: {len(report.errors)} problem(s); see CONTRIBUTING.md, \"Extension points\"")
        return 1
    print("edition guard: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
