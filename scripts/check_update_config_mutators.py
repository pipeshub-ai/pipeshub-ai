#!/usr/bin/env python3
"""Fail when an ``update_config`` mutator ignores the value it was given, or cannot be followed.

``update_config(key, mutate)`` reads the stored value, calls ``mutate(current)`` and writes the result only if the bytes
are still the ones it read; on a lost race it reads again and calls ``mutate`` again. A mutator that returns a value
computed from an earlier snapshot (``lambda _current: record``) therefore overwrites whatever changed in between: a
credential the user removed, a newer grant, another reset's pointer. The rule: a mutator computes from its argument, and
returns ``NO_CHANGE`` when the argument no longer matches what the change assumed; the caller treats that as a lost race.

What is checked, for every call of a function or method named ``update_config*`` with the mutator as the second positional
argument or as ``mutate=``:
  * a lambda or a function defined in the same scope, the same module, or the same class (``self.method``) is followed;
    its first parameter must be used: read (not deleted), not only inside a nested function that rebinds the same name,
    and in a way that can reach the result (not only in a branch a constant condition such as ``or True`` removes);
  * a mutator that is a parameter of the enclosing function is a forwarder and is checked where it is built;
  * a mutator that cannot be followed (a call result, an attribute of another object) is reported.
Also reported: a mutator that replaces a missing value (``current or x``, ``current if isinstance(current, dict) else {}``),
and a call whose result is used as "written" (``if await ...update_config(...)``, ``saved = ...``) when its mutator can
return ``NO_CHANGE``, which also answers True: use ``update_config_changed``.
Known residuals (not detected, review by reading): a parameter used only in a condition whose branches return the same
value; a value passed on to another function that ignores it; a mutator that is a method of another object.
Allowlist: every ``*update_config_mutator_allowlist*.txt`` under ``scripts/`` (``path::enclosing function: reason``, one per
line) for a write that is genuinely unconditional. An entry that matches no finding any more fails too.

Usage: check_update_config_mutators.py [root ...]   (default: every directory under backend/python that has Python code)
Exit 1, one line per finding.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
REPO = SCRIPTS.parent
SKIP_PARTS = {"tests", "__pycache__", "node_modules", "venv", ".venv", "site-packages"}
Func = ast.Lambda | ast.FunctionDef | ast.AsyncFunctionDef


def default_roots() -> list[Path]:
    base = REPO / "backend" / "python"
    return [d for d in sorted(base.iterdir()) if d.is_dir() and not d.name.startswith(".") and d.name not in SKIP_PARTS and any(d.rglob("*.py"))] if base.is_dir() else []


def _first_param(fn: Func) -> str | None:
    params = [*fn.args.posonlyargs, *fn.args.args]
    if params and params[0].arg in ("self", "cls") and not isinstance(fn, ast.Lambda) and len(params) > 1:
        params = params[1:]
    return params[0].arg if params else None


def _const(node: ast.AST) -> bool | None:
    """The truth value of a condition that does not depend on anything, else None."""
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _const(node.operand)
        return None if inner is None else not inner
    if isinstance(node, ast.BoolOp):
        values = [_const(v) for v in node.values]
        if isinstance(node.op, ast.Or):
            if any(v is True for v in values):
                return True
            return False if all(v is False for v in values) else None
        if any(v is False for v in values):
            return False
        return True if all(v is True for v in values) else None
    return None


class _Uses(ast.NodeVisitor):
    """Loads of ``name`` that are live: not deleted, not inside a function that rebinds the name, not in a removed branch."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.live = False

    def visit_Name(self, node: ast.Name) -> None:
        if node.id == self.name and isinstance(node.ctx, ast.Load):
            self.live = True

    def _nested(self, node: Func) -> None:
        params = {a.arg for a in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]}
        params |= {a.arg for a in (node.args.vararg, node.args.kwarg) if a}
        if self.name not in params:
            self.generic_visit(node)

    visit_Lambda = _nested
    visit_FunctionDef = _nested
    visit_AsyncFunctionDef = _nested

    def visit_Assign(self, node: ast.Assign) -> None:
        if all(isinstance(t, ast.Name) and t.id.startswith("_") for t in node.targets):
            return  # `_ = current` keeps the value for nothing
        self.generic_visit(node)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        verdict = _const(node.test)
        if verdict is None:
            self.generic_visit(node)
        else:
            self.visit(node.body if verdict else node.orelse)

    def visit_If(self, node: ast.If) -> None:
        verdict = _const(node.test)
        if verdict is None:
            self.generic_visit(node)
        else:
            for stmt in node.body if verdict else node.orelse:
                self.visit(stmt)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        for value in node.values:
            self.visit(value)
            verdict = _const(value)
            if verdict is (isinstance(node.op, ast.Or)):
                break  # what follows a constant that decides the result is never evaluated


def _is_param(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _empty(node: ast.AST) -> bool:
    return (isinstance(node, (ast.Dict, ast.List, ast.Set, ast.Tuple)) and not getattr(node, "elts", getattr(node, "keys", [1]))) or (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("dict", "list") and not node.args
    )


def defaults_missing_value(fn: Func, name: str) -> str | None:
    """Why a mutator turns an absent or non-record value into a record of its own, else None: ``current or x``, and
    ``current if isinstance(current, dict) else {}``. Such a mutator re-creates a record a disconnect removed."""
    body = [fn.body] if isinstance(fn, ast.Lambda) else fn.body
    compared = {id(v) for stmt in body for n in ast.walk(stmt) if isinstance(n, ast.Compare) for v in (n.left, *n.comparators)}
    for stmt in body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.BoolOp) and id(node) in compared:
                continue  # `(current or {}) != read` compares; it does not replace the value
            if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) and _is_param(node.values[0], name) and len(node.values) > 1:
                return f"`{name} or ...` replaces a missing value with another one"
            if isinstance(node, ast.IfExp) and _is_param(node.body, name) and _empty(node.orelse) and any(_is_param(n, name) for n in ast.walk(node.test)):
                return f"`{name} if isinstance(...) else {{}}` re-creates a record that is gone"
    return None


def can_decline(fn: Func) -> bool:
    body = [fn.body] if isinstance(fn, ast.Lambda) else fn.body
    return any(isinstance(n, ast.Name) and n.id == "NO_CHANGE" for stmt in body for n in ast.walk(stmt))


def uses_param(fn: Func, name: str) -> bool:
    finder = _Uses(name)
    for stmt in [fn.body] if isinstance(fn, ast.Lambda) else fn.body:
        finder.visit(stmt)
    return finder.live


def _bound_names(scope: ast.AST) -> dict[str, ast.AST]:
    """The lambdas and functions bound in ``scope`` (``m = lambda ...``, ``def m``), also inside its if/try/with blocks,
    but not inside the functions it defines."""
    found: dict[str, ast.AST] = {}
    todo = list(getattr(scope, "body", []))
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.setdefault(node.name, node)
            continue
        if isinstance(node, ast.ClassDef):
            continue
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.Lambda, ast.Attribute)):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, node.value)
        for field in ("body", "orelse", "finalbody", "handlers"):
            todo.extend(getattr(node, field, []) or [])
    return found


def _returned_function(factory: ast.AST) -> Func | None:
    """The function a factory builds and returns (``def make(): def mutate(c): ...; return mutate``)."""
    if not isinstance(factory, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return None
    inner = _bound_names(factory)
    for node in ast.walk(factory):
        if isinstance(node, ast.Return) and node.value is not None:
            if isinstance(node.value, ast.Lambda):
                return node.value
            if isinstance(node.value, ast.Name) and node.value.id in inner:
                return inner[node.value.id]  # type: ignore[return-value]
    return None


class _Finder(ast.NodeVisitor):
    def __init__(self, module: ast.Module) -> None:
        self.module = module
        self.scopes: list[ast.AST] = [module]
        self.names: list[str] = []
        self.hits: list[tuple[str, int, str]] = []
        self.statements: set[int] = set()  # the calls whose result is dropped

    def visit_Expr(self, node: ast.Expr) -> None:
        value = node.value.value if isinstance(node.value, ast.Await) else node.value
        if isinstance(value, ast.Call):
            self.statements.add(id(value))
        self.generic_visit(node)

    def _enter(self, node: ast.AST, name: str) -> None:
        self.scopes.append(node)
        self.names.append(name)
        self.generic_visit(node)
        self.names.pop()
        self.scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._enter(node, node.name)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._enter(node, node.name)

    def _function_params(self) -> set[str]:
        out: set[str] = set()
        for scope in self.scopes:
            if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                out |= {a.arg for a in [*scope.args.posonlyargs, *scope.args.args, *scope.args.kwonlyargs]}
        return out

    def _resolve(self, mutate: ast.AST) -> Func | None | str:
        """The function behind ``mutate``; None when it cannot be followed; 'forward' when it is a parameter."""
        if isinstance(mutate, ast.Lambda):
            return mutate
        if isinstance(mutate, ast.Name):
            if mutate.id in self._function_params():
                return "forward"
            for scope in reversed(self.scopes):
                bound = _bound_names(scope).get(mutate.id)
                if bound is not None:
                    return self._resolve(bound) if isinstance(bound, ast.Attribute) else bound  # type: ignore[return-value]
            return None
        if isinstance(mutate, ast.Call) and isinstance(mutate.func, ast.Name):
            for scope in reversed(self.scopes):
                factory = _bound_names(scope).get(mutate.func.id)
                if factory is not None:
                    return _returned_function(factory)
        if isinstance(mutate, ast.Attribute) and isinstance(mutate.value, ast.Name) and mutate.value.id in ("self", "cls"):
            for scope in reversed(self.scopes):
                if isinstance(scope, ast.ClassDef):
                    bound = _bound_names(scope).get(mutate.attr)
                    if bound is not None:
                        return bound  # type: ignore[return-value]
        return None

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        called = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if called.startswith("update_config") and called != "update_config_changed":
            mutate = node.args[1] if len(node.args) >= 2 else next((k.value for k in node.keywords if k.arg == "mutate"), None)
            if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
                self.hits.append((".".join(self.names) or "<module>", node.lineno, "the mutator cannot be followed (the call passes *args or **kwargs)"))
            elif mutate is not None and not isinstance(mutate, (ast.Dict, ast.List, ast.Tuple, ast.Set, ast.Constant, ast.JoinedStr)):
                # (a literal value in that place is another API's update_config(key, value), not a mutator)
                target = self._resolve(mutate)
                scope = ".".join(self.names) or "<module>"
                if target is None:
                    self.hits.append((scope, node.lineno, "the mutator cannot be followed (build it as a lambda or a function in this scope)"))
                elif target != "forward":
                    param = _first_param(target)  # type: ignore[arg-type]
                    if param is None or not uses_param(target, param):  # type: ignore[arg-type]
                        self.hits.append((scope, node.lineno, "the mutator ignores the value it is given; compute from it and return NO_CHANGE when it no longer matches"))
                    else:
                        why = defaults_missing_value(target, param)  # type: ignore[arg-type]
                        if why:
                            self.hits.append((scope, node.lineno, f"the mutator {why}; return NO_CHANGE when the value is not the record it expects"))
                    if id(node) not in self.statements and can_decline(target):  # type: ignore[arg-type]
                        self.hits.append((scope, node.lineno, "the result of update_config is used as 'written', but this mutator can return NO_CHANGE (which also answers True); use update_config_changed"))
        self.generic_visit(node)


def scan(roots: list[Path]) -> list[tuple[str, str, int, str]]:
    found: list[tuple[str, str, int, str]] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if SKIP_PARTS & set(path.parts):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            except SyntaxError:
                continue
            finder = _Finder(tree)
            finder.visit(tree)
            rel = path.resolve().relative_to(REPO).as_posix() if path.resolve().is_relative_to(REPO) else path.as_posix()
            found += [(rel, scope, line, why) for scope, line, why in finder.hits]
    return found


def allowlist(pattern: str = "*update_config_mutator_allowlist.txt") -> dict[str, str]:
    entries: dict[str, str] = {}
    for path in sorted(SCRIPTS.rglob(pattern)):
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            site, _, reason = line.partition(": ")
            if not reason.strip():
                raise SystemExit(f"{path.name}: '{site}' has no reason")
            entries[site.strip()] = reason.strip()
    return entries


def check(roots: list[Path]) -> list[str]:
    allowed = allowlist()
    seen: set[str] = set()
    problems: list[str] = []
    for rel, scope, line, why in scan(roots):
        site = f"{rel}::{scope}"
        if site in allowed:
            seen.add(site)
        else:
            problems.append(f"{rel}:{line} ({scope}): {why}")
    if {str(r) for r in roots} >= {str(r) for r in default_roots()}:
        problems += [f"update_config_mutator_allowlist: '{site}' matches no finding any more; remove it" for site in sorted(set(allowed) - seen)]
    return problems


def main(argv: list[str]) -> int:
    problems = check([Path(a) for a in argv] or default_roots())
    for p in problems:
        print(p)  # noqa: T201 - a command-line tool reports on stdout
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
