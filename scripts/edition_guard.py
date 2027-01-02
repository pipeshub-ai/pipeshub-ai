#!/usr/bin/env python3
"""Keeps edition-only code out of this repository, apart from the paid features it ships itself.

Other editions build on this repository through its extension points (see CONTRIBUTING.md, "Extension
points"); their own code lives in their own repositories. The one exception is the ``ee/`` directories listed
in ``OPEN_EE_ROOTS``: the paid features this repository ships, under the PipesHub Enterprise License (the LICENSE
file in each, and each file's header). A change here therefore fails when it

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
import builtins
import fnmatch
import io
import math
import posixpath
import re
import subprocess
import sys
import tokenize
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

# The ee/ directories this repository ships: the paid features a licence key turns on (permission sync's readers, SAML
# sign-in, sharing dashboards and their reports) and the licence check, kept in their own named directories so the line
# between free and paid stays visible.
# A file under one of these, or an import of one, passes rules 1 and 2. Every other ee/ path or import still fails.
OPEN_EE_ROOTS = (
    "backend/python/app/ee/permission_sync/",
    "backend/python/tests/unit/ee/__init__.py",
    "backend/python/tests/unit/ee/permission_sync/",
    "backend/nodejs/apps/src/ee/modules/license/",
    "backend/nodejs/apps/tests/ee/modules/license/",
    # SAML single sign-on: file roots, since the directories around them hold other features.
    "backend/nodejs/apps/src/ee/modules/auth/controller/saml.controller.ts",
    "backend/nodejs/apps/src/ee/modules/auth/routes/saml.routes.ts",
    "backend/nodejs/apps/src/ee/modules/auth/services/samlDesktopHandoff.service.ts",
    "backend/nodejs/apps/src/ee/modules/auth/utils/passport.adapter.ts",
    "backend/nodejs/apps/ee/tests/modules/auth/controller/saml.controller.relayState.test.ts",
    "backend/nodejs/apps/ee/tests/modules/auth/controller/saml.controller.strategy.test.ts",
    "backend/nodejs/apps/ee/tests/modules/auth/routes/saml.routes.test.ts",
    "backend/nodejs/apps/ee/tests/modules/auth/routes/saml.routes.callback.test.ts",
    "backend/nodejs/apps/ee/tests/modules/auth/routes/saml.gate.test.ts",
    "frontend/ee/app/(public)/auth/sign-in/samlSso/",
    "frontend/ee/lib/auth/",
    "frontend/ee/app/(main)/workspace/authentication/components/forms/xml-upload-field.tsx",
    # Sharing dashboards, and their reports (the Python part).
    "backend/nodejs/apps/src/ee/modules/dashboard-sharing/",
    "backend/nodejs/apps/tests/ee/modules/dashboard-sharing/",
    "frontend/ee/app/(main)/dashboards/",
    "backend/python/app/ee/dashboard_sharing/",
    "backend/python/tests/unit/ee/dashboard_sharing/",
    # The PipesHub Enterprise License, one copy at the top of each ee/ directory above.
    "backend/python/app/ee/LICENSE",
    "backend/python/tests/unit/ee/LICENSE",
    "backend/nodejs/apps/src/ee/LICENSE",
    "backend/nodejs/apps/tests/ee/LICENSE",
    "backend/nodejs/apps/ee/LICENSE",
    "frontend/ee/LICENSE",
)
# Every ee module or path a line names, each judged on its own: a line passes only when all of them are open.
_PYTHON_EE_TARGET = re.compile(r"\bapp\.ee(?:\.\w+)*")
_SCRIPT_EE_TARGET = re.compile(r"""["']((?:@/|(?:\.{1,2}/)+)ee/[^"']*)["']""")


def _open_ee_path(path: str) -> bool:
    """A directory root admits what is under it; a file root admits that file only."""
    return any(path.startswith(root) if root.endswith("/") else path == root for root in OPEN_EE_ROOTS)


_OPEN_PYTHON_PACKAGES = ("app.ee.permission_sync", "app.ee.dashboard_sharing")


def _open_python_import(text: str) -> bool:
    targets = _PYTHON_EE_TARGET.findall(text)
    return bool(targets) and all(any(t == p or t.startswith(f"{p}.") for p in _OPEN_PYTHON_PACKAGES) for t in targets)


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
        return [UNJUDGEABLE] if _constant_only(name) else _built_name_targets(name)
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


# Limit, on purpose: the guard reads names built from constants, and nothing else. In Python that is the class the
# whitelist below admits: str, bytes, int, bool and None constants (ints up to _FOLD_LIMIT); + - * % // (not **);
# unary operators; tuples, lists, sets and dicts; starred spreads; subscripts and slices (``slice(...)`` written out
# included); f-strings; ``chr``/``ord`` of a bounded int; and the pure str/bytes methods in _PURE_METHODS.
# A run-time part is a reference to a variable: a name that is not a language builtin, nor bound inside the name by a
# lambda, a comprehension or ``:=``. A name with no run-time part that this whitelist cannot fold (another builtin, a
# lambda, ``:=``, something refused for safety or too large) fails as unjudgeable: such a name must be a plain string
# literal. Only a name with a run-time part is left unread: the guard checks its constant start, and review the rest.
UNJUDGEABLE = "<an import name built only from constants>"
UNJUDGEABLE_ERROR = "an import name built only from constants must be a plain string literal"
_FOLD_LIMIT = 4096
_PURE_BUILTINS = {"chr": chr, "ord": ord}
_PURE_METHODS = frozenset({
    "format", "format_map", "join", "replace", "strip", "lstrip", "rstrip", "lower", "upper", "casefold", "title",
    "capitalize", "decode", "encode", "removeprefix", "removesuffix", "zfill", "center", "ljust", "rjust", "split",
    "rsplit", "partition", "rpartition", "swapcase",
})
_FOLD_OPS = (ast.Add, ast.Sub, ast.Mult, ast.Mod, ast.FloorDiv)
_FOLD_NODES = (ast.BinOp, ast.UnaryOp, ast.Tuple, ast.List, ast.Set, ast.Dict, ast.Subscript, ast.JoinedStr, ast.Call)
_SCALARS = (str, bytes, int, type(None))
_CODECS = frozenset({"utf-8", "utf8", "ascii", "latin-1", "latin1", "utf-16", "utf-32"})
_CODEC_ERRORS = frozenset({"strict", "ignore", "replace"})
# A format field that looks up an attribute or an item (``{0.__class__}``, ``{0[k]}``), one whose spec holds another
# field (``{:{}}``, a width taken from an argument), and a width or precision past 9999: all refused, so formatting can
# only place constants.
_FORMAT_LOOKUP = re.compile(r"\{[^{}:!]*[.\[]|\{[^{}]*[:!][^{}]*\{")
_FORMAT_WIDE = re.compile(r"\d{5,}")


class _Unfoldable(Exception):
    """An expression outside the whitelist, or a value too large to name a module."""


def _bounded(value: object) -> object:
    if isinstance(value, int) and abs(value) > _FOLD_LIMIT:
        raise _Unfoldable
    if isinstance(value, (str, bytes, tuple, list, set, frozenset, dict)) and len(value) > _FOLD_LIMIT:
        raise _Unfoldable
    return value


def _sized(value: object) -> int:
    return len(value) if isinstance(value, (str, bytes, tuple, list)) else 0


def _precheck(node: ast.expr, values: dict[str, object]) -> None:
    """Refuses, before evaluating ``node`` (its children already folded into ``values``, in order), an operation that
    could build something far larger than its result may be, or format anything but a plain constant."""
    folded = list(values.values())

    def scalars(items: object) -> None:
        if not all(isinstance(x, _SCALARS) for x in items):
            raise _Unfoldable

    def plain_format(text: object) -> None:
        if isinstance(text, str) and (_FORMAT_LOOKUP.search(text) or _FORMAT_WIDE.search(text)):
            raise _Unfoldable

    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        left, right = folded
        count, sized = (left, right) if isinstance(left, int) else (right, left)
        if isinstance(count, int) and _sized(sized) * count > _FOLD_LIMIT:
            raise _Unfoldable
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod) and isinstance(folded[0], (str, bytes)):
        left, right = folded
        if isinstance(left, bytes):
            left = left.decode("latin-1")
        plain_format(left)
        if _FORMAT_WIDE.search(left):
            raise _Unfoldable
        scalars(right.values() if isinstance(right, dict) else right if isinstance(right, tuple) else [right])
    elif isinstance(node, ast.JoinedStr):
        scalars(folded)
        for part in node.values:
            if isinstance(part, ast.FormattedValue) and part.format_spec is not None:
                plain_format(part.format_spec.values[0].value)
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        owner, method = values[node.func.value.id], node.func.attr
        args: list[object] = []
        for arg in node.args:  # a starred argument spreads its folded sequence
            args.extend(values[arg.value.id] if isinstance(arg, ast.Starred) else [values[arg.id]])
        named: dict[object, object] = {}
        for k in node.keywords:  # a ``**`` argument spreads its folded mapping
            named.update(values[k.value.id] if k.arg is None else {k.arg: values[k.value.id]})
        if method in ("format", "format_map"):
            plain_format(owner)
            if method == "format_map":
                scalars(args[0].values() if len(args) == 1 and isinstance(args[0], dict) else [object()])
            else:
                scalars([*args, *named.values()])
        elif method == "join" and args:
            items = list(args[0]) if isinstance(args[0], (tuple, list, set, frozenset, dict, str, bytes)) else []
            if _sized(owner) * max(len(items) - 1, 0) + sum(_sized(x) for x in items) > _FOLD_LIMIT:
                raise _Unfoldable
        elif method == "replace" and len(args) >= 2 and isinstance(owner, (str, bytes)):
            old, new = args[0], args[1]
            if isinstance(old, type(owner)) and isinstance(new, type(owner)):
                times = owner.count(old) if old else len(owner) + 1
                if len(owner) + times * len(new) > _FOLD_LIMIT:
                    raise _Unfoldable
        elif method in ("encode", "decode"):
            codec = args[0] if args else named.get("encoding", "utf-8")
            errors = args[1] if len(args) > 1 else named.get("errors", "strict")
            if not (isinstance(codec, str) and codec.lower() in _CODECS and errors in _CODEC_ERRORS):
                raise _Unfoldable


def _fold(node: ast.expr) -> object:
    """The value of ``node`` when every part of it is in the whitelist above. Children fold first; then the node alone
    is compiled with each child replaced by a name bound to its value, and evaluated with no builtins. Every value,
    on the way and at the end, must fit ``_FOLD_LIMIT``. Raises ``_Unfoldable`` otherwise; nothing else ever runs."""
    if isinstance(node, ast.Constant):
        if not isinstance(node.value, (str, bytes, int, type(None))):
            raise _Unfoldable
        return _bounded(node.value)
    if not isinstance(node, _FOLD_NODES) or (isinstance(node, ast.BinOp) and not isinstance(node.op, _FOLD_OPS)):
        raise _Unfoldable
    if isinstance(node, ast.Call) and not (
        isinstance(node.func, ast.Attribute) and node.func.attr in _PURE_METHODS
        or isinstance(node.func, ast.Name) and node.func.id in _PURE_BUILTINS and not node.keywords
    ):
        raise _Unfoldable
    values: dict[str, object] = {}

    def hole(child: ast.expr) -> ast.expr:
        if isinstance(child, ast.Starred):
            return ast.Starred(value=hole(child.value), ctx=ast.Load())
        name = f"_{len(values)}"
        values[name] = _fold(child)
        return ast.Name(id=name, ctx=ast.Load())

    shallow: ast.expr
    if isinstance(node, ast.BinOp):
        shallow = ast.BinOp(left=hole(node.left), op=node.op, right=hole(node.right))
    elif isinstance(node, ast.UnaryOp):
        shallow = ast.UnaryOp(op=node.op, operand=hole(node.operand))
    elif isinstance(node, (ast.Tuple, ast.List)):
        shallow = type(node)(elts=[hole(e) for e in node.elts], ctx=ast.Load())
    elif isinstance(node, ast.Set):
        shallow = ast.Set(elts=[hole(e) for e in node.elts])
    elif isinstance(node, ast.Dict):
        keys = [None if k is None else hole(k) for k in node.keys]
        shallow = ast.Dict(keys=keys, values=[hole(v) for v in node.values])
    elif isinstance(node, ast.Subscript):
        target = hole(node.value)
        index = node.slice
        if (  # ``slice(a, b, c)`` written out is the slice ``a:b:c``
            isinstance(index, ast.Call) and isinstance(index.func, ast.Name) and index.func.id == "slice"
            and 1 <= len(index.args) <= 3 and not index.keywords and not any(isinstance(a, ast.Starred) for a in index.args)
        ):
            bounds = [None if isinstance(a, ast.Constant) and a.value is None else a for a in index.args]
            index = ast.Slice(*(bounds if len(bounds) > 1 else [None, bounds[0]]))
        if isinstance(index, ast.Slice):
            parts = (index.lower, index.upper, index.step)
            index = ast.Slice(*(None if p is None else hole(p) for p in parts))
        else:
            index = hole(index)
        shallow = ast.Subscript(value=target, slice=index, ctx=ast.Load())
    elif isinstance(node, ast.JoinedStr):
        parts: list[ast.expr] = []
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                spec = None
                if part.format_spec is not None:
                    text = _fold(part.format_spec)
                    spec = ast.JoinedStr(values=[ast.Constant(value=text)])
                part = ast.FormattedValue(value=hole(part.value), conversion=part.conversion, format_spec=spec)
            elif not (isinstance(part, ast.Constant) and isinstance(part.value, str)):
                raise _Unfoldable
            parts.append(part)
        shallow = ast.JoinedStr(values=parts)
    elif isinstance(node.func, ast.Name):  # chr or ord: bound by name, beside the folded argument
        args = [hole(a) for a in node.args]
        values[node.func.id] = _PURE_BUILTINS[node.func.id]
        shallow = ast.Call(func=ast.Name(id=node.func.id, ctx=ast.Load()), args=args, keywords=[])
    else:
        func = ast.Attribute(value=hole(node.func.value), attr=node.func.attr, ctx=ast.Load())
        args = [hole(a) for a in node.args]
        keywords = [ast.keyword(arg=k.arg, value=hole(k.value)) for k in node.keywords]
        shallow = ast.Call(func=func, args=args, keywords=keywords)
    try:
        _precheck(shallow, values)
        code = compile(ast.fix_missing_locations(ast.Expression(body=shallow)), "<constant>", "eval")
        return _bounded(eval(code, {"__builtins__": {}}, values))  # noqa: S307 - whitelisted constants only
    except _Unfoldable:
        raise
    except Exception as error:  # an operation the constants do not support: not a name
        raise _Unfoldable from error


def _literal_name(node: ast.expr | None) -> str | None:
    """The value of a name made only of constants (see the limit above), or None for anything else."""
    if node is None:
        return None
    try:
        value = _fold(node)
    except (_Unfoldable, RecursionError):
        return None
    return value if isinstance(value, str) else None


# Language builtins (``str``, ``bytes``, ``slice``, ``chr``, ``__import__``, ``__builtins__`` ...): a reference to one is
# not a run-time value. A module's own dunders (``__name__``, ``__package__`` ...) are: each module has its own.
_MODULE_DUNDERS = frozenset({"__name__", "__doc__", "__package__", "__loader__", "__spec__", "__file__", "__path__"})
_PYTHON_BUILTINS = frozenset(set(dir(builtins)) - _MODULE_DUNDERS) | {"__builtins__"}


def _constant_only(node: ast.expr | None) -> bool:
    """Whether ``node`` has no run-time part: no reference to a variable. A builtin, a name a lambda, comprehension
    or ``:=`` inside it binds, attributes and calls of those, and every literal and operator are not run-time values.
    Such a name can be judged without running anything, so one the fold cannot read fails."""
    if node is None:
        return False
    bound: set[str] = set()
    for part in ast.walk(node):
        if isinstance(part, (ast.NamedExpr, ast.comprehension)):
            bound |= {n.id for n in ast.walk(part.target) if isinstance(n, ast.Name)}
        elif isinstance(part, ast.Lambda):
            given = part.args
            bound |= {a.arg for a in (*given.posonlyargs, *given.args, *given.kwonlyargs, given.vararg, given.kwarg) if a}
    for part in ast.walk(node):
        if isinstance(part, ast.Name) and part.id not in bound and part.id not in _PYTHON_BUILTINS:
            return False
        if isinstance(part, (ast.Await, ast.Yield, ast.YieldFrom)):
            return False
    return True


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
        return [UNJUDGEABLE] if _constant_only(name) else _built_name_targets(name)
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


def _closed_python_imports(path: str, source: str | None) -> list[tuple[int, int, bool]] | None:
    """The line spans of the statements in ``source`` that import a closed ee package, each with whether it is one
    whose name is built only from constants and cannot be read (unjudgeable), or ``None`` when ``source`` cannot be
    parsed. Parsed, so a second statement on a line, a continued line and a parenthesised list are all read."""
    if source is None:
        return None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    # Python ends a line at LF, CR or CRLF; git at LF only. The git line each of Python's lines is on, by its number.
    git_line = [0, 1]
    for brk in _LINE_BREAK.finditer(source):
        git_line.append(git_line[-1] + (brk.group() != "\r"))
    spans = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Call)):
            targets = _python_import_targets(path, node)
            closed = any(_closed_ee_target(t) for t in targets)
            if closed or UNJUDGEABLE in targets:
                spans.append((git_line[node.lineno], git_line[node.end_lineno or node.lineno], not closed))
    return spans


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


# Limit, on purpose, for scripts: a specifier is read when it is a constant of this subset, and nothing else. String
# and array literals; template literals whose substitutions are in the subset; ``String.raw`` with no substitutions;
# integers (repeat counts, indexes and slice bounds, up to _FOLD_LIMIT); ``+``, and ``-``, ``*``, ``%`` and an exact
# ``/`` of integers; ``...`` of a constant array or string
# inside an array or a call; an index of a constant array or string; and the methods ``concat``, ``join`` (also tagged
# with a plain template), ``slice`` on arrays and strings, and ``repeat``, ``substring``, ``replace``/``replaceAll``
# with string arguments, ``toLowerCase``, ``toUpperCase`` and ``trim`` on strings. Any layout, brackets, comments and
# escapes. Numbers may be written in hex, octal, binary or with a zero fraction; only integral values are read.
# A run-time part is a reference to a variable: a name that is not a property or method, an object key, a literal word
# (``true``, ``null``, ...), an operator keyword (``void``, ``typeof``, ``new``, ``this``, ...) or one of the standard
# globals in _SCRIPT_GLOBALS. A ``require(...)``/``import(...)``
# argument with no run-time part (literals, regular expressions, operators, globals and method calls on them) that this
# subset cannot read fails as unjudgeable: such a specifier must be a plain string literal. An argument with no literal
# at all (``require()`` in prose) is not judged. Only a specifier with a run-time part is left to review.
_SCRIPT_IMPORT_KEYWORD = re.compile(r"\b(?:from|import|require)\b")
# A ``//`` comment runs to a line terminator (LF, CR, U+2028 or U+2029), which ``\s`` then takes; it cannot stop short.
_LINE_COMMENT = r"//[^\n\r\u2028\u2029]*(?![^\n\r\u2028\u2029])"
_SCRIPT_GAP = re.compile(rf"(?:\s|/\*.*?\*/|{_LINE_COMMENT})*", re.S)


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


# A JavaScript line ends at LF, CR (alone or before LF), U+2028 or U+2029. Lines git numbers end at LF only.
_SCRIPT_LINE_BREAK = re.compile(r"\r\n|[\n\r\u2028\u2029]")


def _script_line_start(source: str, i: int) -> int:
    """Where the JavaScript line holding ``source[i]`` starts: just past the nearest line terminator before it."""
    start = source.rfind("\n", 0, i) + 1  # bounds the other searches to this git line
    return max(start, *(source.rfind(c, start, i) + 1 for c in "\r\u2028\u2029"))


def _gap(source: str, i: int) -> int:
    return _SCRIPT_GAP.match(source, i).end()


class _NotConstant(Exception):
    """A script expression outside the subset the guard reads."""


_SCRIPT_NAME = re.compile(r"[A-Za-z_$][\w$]*")
# A number literal: decimal (with a fraction or exponent), hex, octal or binary. Only an integral value is read.
_SCRIPT_INT = re.compile(r"-?(?:0[xX][0-9a-fA-F]+|0[oO][0-7]+|0[bB][01]+|(?:0|[1-9]\d*)(?:\.\d*)?(?:[eE][+-]?\d+)?)(?![\w$])")
_SCRIPT_NUMBER_TOKEN = re.compile(r"[\w.]*")
_STRING_RAW = re.compile(r"String\s*\.\s*raw\s*`")
_STRING_METHODS = frozenset({"concat", "repeat", "slice", "substring", "replace", "replaceAll", "toLowerCase",
                             "toUpperCase", "trim"})
_ARRAY_METHODS = frozenset({"concat", "join", "slice"})


def _js_string(value: object) -> str:
    """JavaScript's ToString of a value the subset builds: a string, an integer, or an array of those."""
    if isinstance(value, list):
        return ",".join(_js_string(v) for v in value)
    return str(value)


def _js_bounded(value: object) -> object:
    if isinstance(value, (str, list)) and len(value) > _FOLD_LIMIT or isinstance(value, int) and abs(value) > _FOLD_LIMIT:
        raise _NotConstant
    return value


def _script_items(source: str, i: int, close: str) -> tuple[list[object], int]:
    """Comma-separated items up to ``close`` (array elements or call arguments), ``...`` of a constant array or string
    spread in place; ``i`` is just past the opening bracket. Returns them and the index past ``close``."""
    items: list[object] = []
    i = _gap(source, i)
    while i < len(source) and source[i] != close:
        spread = source.startswith("...", i)
        value, i = (_script_term if spread else _script_expr)(source, i + 3 if spread else i)
        if spread:
            if not isinstance(value, (str, list)):
                raise _NotConstant
            items.extend(value)
        else:
            items.append(value)
        if i < len(source) and source[i] == ",":
            i = _gap(source, i + 1)
        elif i >= len(source) or source[i] != close:
            raise _NotConstant
    if i >= len(source):
        raise _NotConstant
    return items, _gap(source, i + 1)


def _script_template(source: str, i: int, raw: bool = False) -> tuple[str, int]:
    """A template at ``source[i]`` (its backtick), substitutions folded; a raw one (``String.raw``) keeps its escapes
    as written and takes no substitutions."""
    i, value = i + 1, ""
    while i < len(source) and source[i] != "`":
        if source[i] == "\\" and i + 1 < len(source):
            if raw:
                value, i = value + source[i : i + 2], i + 2
            else:
                char, i = _script_escape(source, i)
                value += char
        elif source.startswith("${", i):
            if raw:
                raise _NotConstant
            inner, i = _script_expr(source, i + 2)
            if i >= len(source) or source[i] != "}":
                raise _NotConstant
            value, i = value + _js_string(inner), i + 1
        else:
            value, i = value + source[i], i + 1
    if i >= len(source):
        raise _NotConstant
    return _js_bounded(value), _gap(source, i + 1)


def _script_string(source: str, i: int) -> tuple[str, int]:
    """A quoted string at ``source[i]`` (its quote), escapes applied, and the index just past its closing quote."""
    quote, value, i = source[i], "", i + 1
    while i < len(source) and source[i] != quote:
        if source[i] == "\\" and i + 1 < len(source):
            piece, i = _script_escape(source, i)
            value += piece
        else:
            value, i = value + source[i], i + 1
    if i >= len(source):
        raise _NotConstant
    return _js_bounded(value), i + 1


def _script_primary(source: str, i: int) -> tuple[object, int]:
    i = _gap(source, i)
    if i >= len(source):
        raise _NotConstant
    char = source[i]
    if char in "'\"":
        value, i = _script_string(source, i)
        return value, _gap(source, i)
    if char == "`":
        return _script_template(source, i)
    if (raw := _STRING_RAW.match(source, i)):
        return _script_template(source, raw.end() - 1, raw=True)
    if char == "[":
        items, i = _script_items(source, i + 1, "]")
        return _js_bounded(items), i
    if char == "(":
        value, i = _script_expr(source, i + 1)
        if i >= len(source) or source[i] != ")":
            raise _NotConstant
        return value, _gap(source, i + 1)
    if (number := _SCRIPT_INT.match(source, i)):
        text = number.group()
        digits = text.lstrip("-")
        value = float(text) if digits[:2].lower() not in ("0x", "0o", "0b") else int(text, 0)
        if isinstance(value, float) and not value.is_integer():  # 1e999 reads as inf; a huge int is bounded below
            raise _NotConstant
        return _js_bounded(int(value)), _gap(source, number.end())
    raise _NotConstant


def _js_replace(text: str, old: str, new: str, every: bool) -> str:
    """``replace``/``replaceAll`` with string arguments, the replacement's ``$$``, ``$&``, ``$` `` and ``$'`` applied."""
    out, start, at = [], 0, text.find(old)
    while at != -1:
        swap = re.sub(r"\$([$&`'])", lambda m: {"$": "$", "&": old, "`": text[:at], "'": text[at + len(old):]}[m.group(1)], new)
        out += [text[start:at], swap]
        start = at + len(old)
        if not every:
            break
        at = text.find(old, start + (0 if old else 1)) if start + (0 if old else 1) <= len(text) else -1
        _js_bounded("".join(out))
    return "".join([*out, text[start:]])


def _script_method(value: object, name: str, args: list[object]) -> object:
    """One call of the subset's string and array methods on a constant, with constant arguments."""
    ints = all(isinstance(a, int) for a in args)
    if isinstance(value, list) and name in _ARRAY_METHODS:
        if name == "concat":
            return [*value, *(x for a in args for x in (a if isinstance(a, list) else [a]))]
        if name == "join" and len(args) <= 1:
            sep = _js_string(args[0]) if args else ","
            if len(sep) * max(len(value) - 1, 0) > _FOLD_LIMIT:
                raise _NotConstant
            return sep.join(_js_string(v) for v in value)
        if name == "slice" and ints and len(args) <= 2:
            return value[slice(*args)] if len(args) == 2 else value[args[0] if args else 0 :]
    if isinstance(value, str) and name in _STRING_METHODS:
        if name == "concat":
            return value + "".join(_js_string(a) for a in args)
        if name == "repeat" and ints and len(args) == 1 and 0 <= args[0] and len(value) * args[0] <= _FOLD_LIMIT:
            return value * args[0]
        if name == "slice" and ints and len(args) <= 2:
            return value[slice(*args)] if len(args) == 2 else value[args[0] if args else 0 :]
        if name == "substring" and ints and len(args) <= 2:
            start = min(max(args[0], 0), len(value)) if args else 0
            end = min(max(args[1], 0), len(value)) if len(args) > 1 else len(value)
            return value[min(start, end) : max(start, end)]
        if name in ("replace", "replaceAll") and len(args) >= 2 and all(isinstance(a, str) for a in args[:2]):
            return _js_replace(value, args[0], args[1], every=name == "replaceAll")
        if name in ("toLowerCase", "toUpperCase", "trim") and not args:
            return {"toLowerCase": str.lower, "toUpperCase": str.upper, "trim": str.strip}[name](value)
    raise _NotConstant


def _script_term(source: str, i: int) -> tuple[object, int]:
    """A primary with its postfix: an index (``[0]``), a method call, or ``.join`` tagged with a plain template."""
    value, i = _script_primary(source, i)
    while i < len(source):
        if source[i] == "[":
            index, i = _script_expr(source, i + 1)
            if i >= len(source) or source[i] != "]" or not isinstance(index, int) or isinstance(value, int):
                raise _NotConstant
            if not 0 <= index < len(value):
                raise _NotConstant
            value, i = value[index], _gap(source, i + 1)
        elif source[i] == "." and not source.startswith("...", i):
            name = _SCRIPT_NAME.match(source, _gap(source, i + 1))
            if name is None:
                raise _NotConstant
            j = _gap(source, name.end())
            if name.group() == "join" and isinstance(value, list) and source.startswith("`", j):
                sep, i = _script_template(source, j)  # a tagged template: its one string is the separator
                if "${" in source[j:i]:
                    raise _NotConstant
                value = _script_method(value, "join", [sep])
            elif source.startswith("(", j):
                args, i = _script_items(source, j + 1, ")")
                value = _script_method(value, name.group(), args)
            else:
                raise _NotConstant
            value = _js_bounded(value)
        else:
            break
    return value, i


def _script_product(source: str, i: int) -> tuple[object, int]:
    """Terms joined by ``*``, ``/`` and ``%``: integers only, and a division only when it is exact."""
    value, i = _script_term(source, i)
    while i < len(source) and source[i] in "*/%" and not source.startswith(("**", "*=", "/=", "%="), i):
        op = source[i]
        right, i = _script_term(source, i + 1)
        if not (type(value) is int and type(right) is int) or (op != "*" and right == 0):
            raise _NotConstant
        if op == "/" and value % right:
            raise _NotConstant
        # JavaScript's % keeps the dividend's sign; an exact / is the integer quotient.
        value = _js_bounded(value * right if op == "*" else value // right if op == "/" else int(math.fmod(value, right)))
    return value, i


def _script_expr(source: str, i: int) -> tuple[object, int]:
    """Products joined by ``+`` and ``-``: integers add and subtract, anything else concatenates as strings."""
    value, i = _script_product(source, i)
    while i < len(source) and source[i] in "+-" and not source.startswith(("++", "--", "+=", "-="), i):
        op = source[i]
        right, i = _script_product(source, i + 1)
        both = type(value) is int and type(right) is int
        if op == "-":
            if not both:
                raise _NotConstant
            value = _js_bounded(value - right)
        else:
            value = _js_bounded(value + right if both else _js_string(value) + _js_string(right))
    return value, i


def _script_constant(source: str, i: int) -> tuple[str, int] | None:
    """The specifier after an import keyword at ``source[i:]``: a call's first argument (``require(...)``,
    ``import(...)``) or the string after ``from``, when it is a constant of the subset; its text and where it ends."""
    i = _gap(source, i)
    try:
        if source.startswith("(", i):
            value, i = _script_expr(source, i + 1)
            if i >= len(source) or source[i] not in ",)":
                return None
            i += 1
        elif source.startswith(("'", '"'), i):  # an import declaration's specifier: its span ends with the string
            value, i = _script_string(source, i)
        else:
            value, i = _script_primary(source, i)
    except (_NotConstant, RecursionError):
        return None
    return _js_string(value), i


_SCRIPT_LITERAL_WORDS = frozenset({"true", "false", "null", "undefined", "NaN", "Infinity"})
# Operator keywords and ``this``: never a variable.
_SCRIPT_KEYWORDS = frozenset({"void", "typeof", "new", "delete", "in", "instanceof", "of", "this"})
# Standard globals: a reference to one is not a run-time value.
_SCRIPT_GLOBALS = frozenset({
    "String", "Number", "Array", "Object", "JSON", "Math", "decodeURIComponent", "encodeURIComponent", "decodeURI",
    "encodeURI", "escape", "unescape", "atob", "btoa", "Buffer", "RegExp", "Boolean", "parseInt", "parseFloat",
    "isNaN", "isFinite", "globalThis", "global", "eval", "Function",
})
_SCRIPT_CLOSERS = {"(": ")", "[": "]", "{": "}"}
_SCRIPT_REGEX = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/[A-Za-z]*")


def _script_has_runtime_part(source: str, i: int) -> tuple[bool, int]:
    """Whether the argument at ``source[i:]`` (just inside an import call's parenthesis, up to its first top-level
    comma or the closing parenthesis) uses a run-time value, and where the argument ends. A run-time value is a
    reference to a variable: a name that is not a property or method after ``.``, an object key, a literal word, an
    operator keyword (``void``, ``typeof``, ``this``, ...) or one of ``_SCRIPT_GLOBALS``. Anything it cannot read to the end, and an argument with no literal in it
    (``require()``, ``import(...)`` in prose, a method named ``import()``), counts as run-time, so it is never failed."""
    closers: list[str] = []  # brackets and template substitutions still open; "`" resumes a template at its "}"
    in_template = False
    after_dot = False
    after_value = False  # the last token ends a value, so a "/" divides rather than starting a regular expression
    literal = False  # a string, template, number, array or regular expression: something constant to judge
    while i < len(source):
        char = source[i]
        if in_template:
            if char == "\\":
                i += 2
            elif char == "`":
                in_template, i, after_value = False, i + 1, True
            elif source.startswith("${", i):
                closers.append("`")
                in_template, i = False, i + 2
            else:
                i += 1
            continue
        if char.isspace() or source.startswith(("//", "/*"), i):
            i = _gap(source, i) if _gap(source, i) > i else i + 1
            continue
        value = False
        if char in "'\"":
            i += 1
            while i < len(source) and source[i] != char and source[i] != "\n":
                i += 2 if source[i] == "\\" else 1
            i, literal, value = i + 1, True, True
        elif char == "`":
            in_template, i, literal = True, i + 1, True
        elif char == "/" and not after_value:
            regex = _SCRIPT_REGEX.match(source, i)
            if regex is None:
                return True, i
            i, literal, value = regex.end(), True, True
        elif char in _SCRIPT_CLOSERS:
            closers.append(_SCRIPT_CLOSERS[char])
            i, literal = i + 1, literal or char == "["
        elif char in ")]}":
            if not closers:  # the call's own parenthesis: the argument ended without a run-time part, if it had any
                return not literal, i
            if closers.pop() == "`":
                in_template = True
            i, value = i + 1, True
        elif char in ",;" and not closers:
            return not literal, i
        elif source.startswith("...", i):
            i += 3
        elif char == ".":
            i, after_dot, after_value = i + 1, True, False
            continue
        elif (word := _SCRIPT_NAME.match(source, i)) is not None:
            name, end = word.group(), word.end()
            key = closers[-1:] == ["}"] and source.startswith(":", _gap(source, end))
            if not (after_dot or key or name in _SCRIPT_LITERAL_WORDS or name in _SCRIPT_KEYWORDS or name in _SCRIPT_GLOBALS):
                return True, i
            i, literal, value = end, literal or (not after_dot and name in _SCRIPT_LITERAL_WORDS), True
        elif char.isdigit():
            i, literal, value = _SCRIPT_NUMBER_TOKEN.match(source, i).end(), True, True
        else:
            i += 1
        after_dot, after_value = False, value
    return True, i


# What may stand between an import or export declaration's keyword and its ``from``: names (``\\u`` escapes and any
# non-ASCII character included, which covers joiners and combining marks),
# quoted export names, ``*``, braces, commas and comments. Read for at most _CLAUSE_LIMIT characters back. Every
# alternative starts with its own character and a block comment ends at its first ``*/``, so each position has one
# reading and a failed match does not backtrack over every split. A ``*`` is either followed by a comment or is not the
# start of ``*/``.
_BLOCK_COMMENT = r"/\*[^*]*\*+(?:[^/*][^*]*\*+)*/"
_CLAUSE = re.compile(
    rf"(?:[\w$\s{{}},\x80-\U0010ffff]|\*(?:{_BLOCK_COMMENT}|{_LINE_COMMENT}|(?!/))|{_LINE_COMMENT}|{_BLOCK_COMMENT}"
    r"""|'(?:[^'\\\n]|\\(?:\r\n|[\s\S]))*'|"(?:[^"\\\n]|\\(?:\r\n|[\s\S]))*"|\\u(?:[0-9a-fA-F]{4}|\{[0-9a-fA-F]+\}))*"""
)
_CLAUSE_LIMIT = 20000
_DECLARATION_KEYWORD = re.compile(r"\b(?:import|export)\b")


def _declaration_start(source: str, at: int) -> int:
    """Where the declaration whose ``from`` is at ``source[at]`` starts: its ``import``/``export`` keyword, so a deletion
    inside a multi-line clause touches the import. ``at`` itself when the clause holds anything else (a string, ``=``).
    The furthest keyword whose text up to ``from`` is a clause wins: one in a comment inside the clause fails or is
    covered by the real one, and one on a ``//`` line before the declaration is skipped."""
    for keyword in _DECLARATION_KEYWORD.finditer(source, max(at - _CLAUSE_LIMIT, 0), at):
        before = source[_script_line_start(source, keyword.start()) : keyword.start()]
        if not before.lstrip().startswith("//") and _CLAUSE.fullmatch(source, keyword.end(), at):
            return keyword.start()
    return at


def _closed_script_imports(path: str, source: str | None) -> list[tuple[int, int, bool]] | None:
    """The (first, last) line of every script import in ``source`` that names a closed ee/ target (an ``@/ee/`` alias,
    or a relative specifier that resolves under an ee/ directory no open root admits), or whose specifier is built only
    from constants and cannot be read (the third item, True). None when there is no source."""
    if source is None:
        return None
    spans = []
    for match in _SCRIPT_IMPORT_KEYWORD.finditer(source):
        found = _script_constant(source, match.end())
        if found is None:
            call = _gap(source, match.end())
            if (
                match.group() in ("require", "import")
                and source.startswith("(", call)
                # Not a method call: this line, before the keyword, does not end with ".".
                and not source[_script_line_start(source, match.start()) : match.start()].rstrip().endswith(".")
                and not (judged := _script_has_runtime_part(source, call + 1))[0]
            ):
                line = source.count("\n", 0, match.start()) + 1
                spans.append((line, source.count("\n", 0, judged[1]) + 1, True))
            continue
        spec, stop = found
        if spec.startswith("@/"):
            closed = spec.startswith("@/ee/")
        elif spec.startswith(("./", "../")):
            closed = _closed_ee_target(posixpath.normpath(posixpath.join(posixpath.dirname(path), spec)))
        else:
            closed = False
        if closed:
            start = _declaration_start(source, match.start()) if match.group() == "from" else match.start()
            spans.append((source.count("\n", 0, start) + 1, source.count("\n", 0, stop) + 1, False))
    return spans

PYTHON_SOURCES = (".py", ".pyi")
SCRIPT_SOURCES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
PYTHON_IMPORTS = (
    re.compile(r"(?:^|\r)\s*(?:from|import)\s+app\.ee(?:\.|\s|$)"),  # a bare CR starts a line in Python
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
# The header as a file declares it: a comment line that starts with the sentence, not a quote of it in prose or a string.
# Other files' lines (Python's, and any text's) end at LF, CR or CRLF; a form feed or U+2028 is not a line break there.
_LINE_BREAK = re.compile(r"\r\n|[\n\r]")
_HEADER_LINE = re.compile(r"^\s*(?:#|//|/\*+|\*|<!--)\s*" + re.escape(ENTERPRISE_HEADER))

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
    for line in diff.split("\n"):  # git ends a line at LF only; a CR or U+2028 inside one is part of it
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


def deleted_next_to(diff: str) -> dict[str, set[int]]:
    """For each hunk of a unified diff (``-U0``) that only deletes lines, the two lines of the new file on either side
    of the gap: a deletion inside a statement changes it without adding a line."""
    out: dict[str, set[int]] = {}
    path: str | None = None
    for line in diff.split("\n"):
        if line.startswith("+++ "):
            target = line[4:].strip()
            path = None if target == "/dev/null" else target.removeprefix("b/")
        elif path is not None and (hunk := re.match(r"@@ -\d+(?:,\d+)? \+(\d+),0 @@", line)):
            out.setdefault(path, set()).update((int(hunk.group(1)), int(hunk.group(1)) + 1))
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
    touched = {path: set(numbers) for path, numbers in added_at.items()}
    beside_deletions = deleted_next_to(diff)
    for path, numbers in beside_deletions.items():
        touched.setdefault(path, set()).update(numbers)
    # Per parsed Python file, and per script file read whole (so a specifier on the line after ``require(`` is still
    # judged): the line each closed or unjudgeable import this diff adds, changes or deletes a line of is reported at
    # (its first touched line), with whether it is unjudgeable; None for a file that could not be read.
    parsed: dict[str, dict[int, bool] | None] = {}
    # The lines beside a deletion in a file that was read but did not parse, for the line-alone check below.
    unparsed_beside: list[AddedLine] = []
    for path in (p for p in touched if p.endswith(PYTHON_SOURCES + SCRIPT_SOURCES)):
        reader = _closed_python_imports if path.endswith(PYTHON_SOURCES) else _closed_script_imports
        source = read(path)
        spans = reader(path, source)
        if spans is None and source is not None:
            text = source.split("\n")
            near = sorted(n for n in beside_deletions.get(path, ()) if 0 < n <= len(text))
            unparsed_beside += [AddedLine(path, n, text[n - 1]) for n in near]
        parsed[path] = None if spans is None else {
            min(hit): unjudgeable
            for start, end, unjudgeable in spans
            if (hit := touched[path] & set(range(start, end + 1)))
        }
    # Every file the diff changes, including one it only deletes lines from, and every new file under an open root,
    # an empty one included (its diff has no lines), read as it now stands.
    changed = (
        set(added_at)
        | {m.group(1) for m in re.finditer(r"^\+\+\+ b/(.+)$", diff, re.M)}
        | {p for p in added_paths if _open_ee_path(p)}
    )
    for path in sorted(changed):
        if posixpath.basename(path) == "LICENSE":
            continue
        source = read(path)
        if source is None:
            continue
        breaks = _SCRIPT_LINE_BREAK if path.endswith(SCRIPT_SOURCES) else _LINE_BREAK
        headed = any(_HEADER_LINE.match(line) for line in breaks.split(source)[:HEADER_LINES])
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
    imports = []  # (path, line, unjudgeable)
    for path, closed in parsed.items():
        imports.extend((path, number, unjudgeable) for number, unjudgeable in (closed or {}).items())
    for line in [*lines, *unparsed_beside]:
        if parsed.get(line.path) is not None:
            continue
        # No whole file to read: the line alone.
        python_import = any(p.search(line.text) for p in PYTHON_IMPORTS) and not _open_python_import(line.text)
        script_import = any(_closed_ee_target(t) for t in _script_relative_targets(line.path, line.text)) or (
            any(p.search(line.text) for p in SCRIPT_IMPORTS) and not _open_script_import(line.path, line.text)
        )
        if line.path.endswith(PYTHON_SOURCES) and python_import or line.path.endswith(SCRIPT_SOURCES) and script_import:
            imports.append((line.path, line.number, False))
    for path, number, unjudgeable in sorted(set(imports)):
        if unjudgeable:
            report.errors.append(f"{path}:{number}: {UNJUDGEABLE_ERROR}")
        elif path.endswith(PYTHON_SOURCES):
            report.errors.append(f"{path}:{number}: imports an edition package; use an extension point instead")
        else:
            report.errors.append(f"{path}:{number}: imports an edition directory; use an extension point instead")
    for line in lines:
        where = f"{line.path}:{line.number}"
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
    # Decoded without newline translation: a bare CR inside a line stays part of it, as git counts lines. A file git
    # diffs as text need not be UTF-8 (a PDF without NUL bytes): its bytes are replaced, and its ASCII still checked.
    return subprocess.run(["git", *args], cwd=REPO, check=True, capture_output=True).stdout.decode("utf-8", "replace")


def _decode(path: str, data: bytes) -> str | None:
    """A file's text, or ``None`` when it is not text. A Python source is read in the encoding it declares (PEP 263),
    as the interpreter reads it: a latin-1 module that imports an edition package must not pass as unreadable. A source
    whose declaration is unknown or does not fit its bytes is still text, so its ASCII (a licence marker) is checked."""
    if path.endswith(PYTHON_SOURCES):
        try:
            encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
            return data.decode(encoding)
        except (SyntaxError, UnicodeDecodeError, LookupError):
            return data.decode("utf-8", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _untracked() -> list[str]:
    return [p for p in _git("ls-files", "--others", "--exclude-standard").splitlines() if p]


def _untracked_diff(paths: list[str]) -> str:
    """An untracked file as a diff that adds every line of it."""
    parts: list[str] = []
    for path in paths:
        try:
            text = _decode(path, (REPO / path).read_bytes())  # no newline translation: git's lines end at LF
        except OSError:
            continue
        if text is None:
            continue
        lines = text.removesuffix("\n").split("\n") if text else []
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
                return _decode(path, (REPO / path).read_bytes())  # no newline translation: git's lines end at LF
            except OSError:
                return None

        return files, read_file
    files = [p for p in _git("ls-tree", "-r", "--name-only", "HEAD").splitlines() if p]

    def read_blob(path: str) -> str | None:
        shown = subprocess.run(["git", "show", f"HEAD:{path}"], cwd=REPO, capture_output=True)
        return _decode(path, shown.stdout) if shown.returncode == 0 else None  # None: a binary file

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
