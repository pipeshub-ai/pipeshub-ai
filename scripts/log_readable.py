#!/usr/bin/env python3
"""Rewrite Python log calls so they read at a glance (docs/logging.md, "Conventions").

1. An emoji in a log call's text, as scripts/log_emoji.py finds it, goes with one space beside it:
   "✅ Synced {n}" becomes "Synced {n}". The rest of the text stays as it was.
2. A caught exception in a log call's text, ``{e}``, ``{str(e)}``, ``str(e)`` or a ``%s`` argument ``e`` where ``e`` is
   what the enclosing ``except ... as e`` bound, becomes ``error_text(e)`` (app.utils.error_class): ``str()`` of a
   timeout is "", which left a line ending in a colon. A call that already writes ``type(e)`` or names an exception class is left alone.

Only the direct arguments of a log call change, never a ``raise``'s message or a keyword such as ``exc_info=e``.
``from app.utils.error_class import error_text`` is added after the file's imports; run
``ruff check --select I --fix`` on the changed files afterwards to sort it in. A file that binds ``error_text`` itself
(a local, a parameter) imports it as ``_error_text`` instead. A file the error_class module imports (it would import
itself), or that defines or imports its own ``error_text`` at module level, keeps its exception text. Every rewrite is checked: a
file whose syntax tree changed beyond string text and those calls is left alone and reported. A second run changes
nothing.

Usage: log_readable.py <file or directory>...   (run from the repository root)
"""
import ast
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from log_emoji import EMOJI, LOG_METHODS

HELPER = "error_text"
ALIASES = ("_error_text", "error_text_of")  # for a file that binds error_text itself (a local, a parameter)
HELPER_MODULE = "app.utils.error_class"
PYTHON_ROOT = os.path.join("backend", "python")
# Files whose own tests keep them light or unchanged: error_class loads the web and model stacks. Their emoji still go.
KEEPS_ERROR_TEXT = frozenset(os.path.abspath(os.path.join(PYTHON_ROOT, "app", *p.split("/"))) for p in (
    "sandbox/docker_proxy.py",  # test_sec_a_sandbox_egress.py: starts without the app's dependencies
    "agent_loop_lib/sandbox/coding/egress_firewall.py",  # test_r25ops_fu1_import_graph.py: loaded by the sandbox broker
    "agent_loop_lib/sandbox/capacity.py",  # test_state_dir_fallback.py: a small process imports the governor alone
    "modules/parsers/parse_pool.py",  # test_parse_pool_off_pin.py: pinned to its reviewed text
    "modules/parsers/pdf/table_detector.py",  # the same
))
_NAMES_A_TYPE = re.compile(r"\b[A-Z][a-z]\w*(?:Error|Exception)\b")  # "failed with a ValueError: %s" already says what
_CONVERSION = re.compile(r"%[-#0 +]*\d*(?:\.\d+)?([a-zA-Z])")
_RUN = re.compile(f"( ?)((?:{EMOJI.pattern}[\\u200d\\ufe0f]*)+)( *)")


def _strip_emoji(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        if m.group(3):
            return m.group(1)
        after = text[m.end():m.end() + 1]
        return m.group(1) if after.isalnum() or after == "{" else ""
    return _RUN.sub(repl, text)


class _Source:
    def __init__(self, text: str) -> None:
        self.text = text
        self.starts = [0]
        for line in text.splitlines(keepends=True):
            self.starts.append(self.starts[-1] + len(line))
        self.lines = text.splitlines(keepends=True)

    def offset(self, lineno: int, col: int) -> int:
        """ast's column is in UTF-8 bytes."""
        return self.starts[lineno - 1] + len(self.lines[lineno - 1].encode()[:col].decode())

    def span(self, node: ast.AST) -> tuple[int, int]:
        return self.offset(node.lineno, node.col_offset), self.offset(node.end_lineno, node.end_col_offset)


def _apply(text: str, edits: list[tuple[int, int, str]]) -> str:
    for start, end, new in sorted(set(edits), reverse=True):
        text = text[:start] + new + text[end:]
    return text


def _log_calls(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in LOG_METHODS:
            yield node


def _operands(node: ast.expr):
    """``node``, or the operands of its ``%`` and ``+``."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mod, ast.Add)):
        yield from _operands(node.left)
        yield from _operands(node.right)
    else:
        yield node


def _text_nodes(node: ast.expr):
    """The parts of an argument that are log text, as log_emoji reads them."""
    for part in _operands(node):
        if isinstance(part, ast.JoinedStr) or (isinstance(part, ast.Constant) and isinstance(part.value, str)):
            yield part


def strip_emoji(text: str) -> tuple[str, int]:
    src = _Source(text)
    edits = []
    for call in _log_calls(ast.parse(text)):
        for arg in [*call.args, *(k.value for k in call.keywords)]:
            for node in _text_nodes(arg):
                start, end = src.span(node)
                old = text[start:end]
                if EMOJI.search(old):
                    edits.append((start, end, _strip_emoji(old)))
    return _apply(text, edits), len(edits)


def _caught(node: ast.expr, names: frozenset[str]) -> str | None:
    """The bound exception's name if ``node`` is ``e`` or ``str(e)``."""
    if isinstance(node, ast.Name) and node.id in names:
        return node.id
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "str"
            and len(node.args) == 1 and not node.keywords):
        return _caught(node.args[0], names)
    return None


def _literals(node: ast.expr):
    for part in _text_nodes(node):
        if isinstance(part, ast.Constant):
            yield part.value
        else:
            yield from (v.value for v in part.values if isinstance(v, ast.Constant))


def _names_type(call: ast.Call, names: frozenset[str]) -> bool:
    for n in ast.walk(call):
        if isinstance(n, ast.Attribute) and n.attr == "__class__":
            return True
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "type"
                and n.args and isinstance(n.args[0], ast.Name) and n.args[0].id in names):
            return True
    return False


def _error_edits(call: ast.Call, names: frozenset[str], src: _Source, helper: str) -> list[tuple[int, int, str]]:
    if _names_type(call, names):
        return []
    edits = []

    def take(node: ast.expr) -> None:
        if name := _caught(node, names):
            start, end = src.span(node)
            edits.append((start, end, f"{helper}({name})"))

    args = call.args[1 if call.func.attr == "log" else 0:]
    if not args or any(_NAMES_A_TYPE.search(t) for t in _literals(args[0])):
        return []
    for part in _operands(args[0]):
        if isinstance(part, ast.JoinedStr):
            for v in part.values:
                if isinstance(v, ast.FormattedValue) and v.format_spec is None and v.conversion in (-1, ord("s")):
                    take(v.value)
        else:
            take(part)
    for arg, conversion in zip(args[1:], _conversions(args[0], len(args) - 1)):
        if conversion == "s":
            take(arg)
    return edits


def _conversions(fmt: ast.expr, count: int) -> list[str]:
    """The conversion that prints each ``%`` argument. When they cannot be paired up (a format built at run time, a
    ``*`` width), every argument counts as ``%s``, or as ``%r`` when the text has one."""
    text = "".join(str(p.value) for p in _operands(fmt) if isinstance(p, ast.Constant))
    found = _CONVERSION.findall(text.replace("%%", ""))
    return found if len(found) == count and "*" not in text else ["r" if "%r" in text else "s"] * count


def _handlers(tree: ast.AST, names: frozenset[str] = frozenset()):
    """Each log call with the exception names bound by the ``except`` clauses around it."""
    for child in ast.iter_child_nodes(tree):
        inner = names | {child.name} if isinstance(child, ast.ExceptHandler) and child.name else names
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr in LOG_METHODS and inner:
            yield child, inner
        yield from _handlers(child, inner)


def _is_helper_import(node: ast.stmt) -> bool:
    return isinstance(node, ast.ImportFrom) and node.module == HELPER_MODULE and node.level == 0


def _bound(tree: ast.AST, *, reads: bool = True) -> set[str]:
    """Every name the file binds (and reads, unless ``reads`` is false), in any scope, except through the helper's import."""
    names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and (reads or not isinstance(n.ctx, ast.Load)):
            names.add(n.id)
        elif isinstance(n, ast.arg):
            names.add(n.arg)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
            names.add(n.name)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            names.update(n.names)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            names.add(n.rest)
        elif isinstance(n, (ast.Import, ast.ImportFrom)) and not _is_helper_import(n):
            names.update((a.asname or a.name).split(".")[0] for a in n.names)
    return names


def _helper_name(tree: ast.Module) -> tuple[str | None, bool]:
    """The name the file calls the helper by, and whether it already imports it under that name. ``None`` for a file
    that defines or imports an ``error_text`` of its own at module level: its log calls may mean that one."""
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and stmt.name == HELPER:
            return None, False
        if isinstance(stmt, (ast.Import, ast.ImportFrom)) and not _is_helper_import(stmt) and any(
                (a.asname or a.name) == HELPER for a in stmt.names):
            return None, False
    for stmt in tree.body:
        if _is_helper_import(stmt):
            for a in stmt.names:
                if a.name == HELPER:
                    local = a.asname or HELPER
                    return (local, True) if local not in _bound(tree, reads=False) else (None, False)
    used = _bound(tree)
    # A name bound nowhere else in the file, so no scope can turn a rewritten call into a call on a string.
    return next((name for name in (HELPER, *ALIASES) if name not in used), None), False


def _import_line(tree: ast.Module, src: _Source, helper: str) -> tuple[int, str]:
    """The import and where it goes: after the last top-level import before the first definition, marked for
    ruff's E402 when code runs above it."""
    line = f"from {HELPER_MODULE} import {HELPER}" + (f" as {helper}" if helper != HELPER else "") + "\n"
    has_doc = ast.get_docstring(tree, clean=False) is not None
    last = None
    code_above = seen_code = False
    for i, stmt in enumerate(tree.body):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            break
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            last, code_above = stmt, seen_code
        elif not (i == 0 and has_doc) and not isinstance(stmt, (ast.If, ast.Try)):
            seen_code = True
    if last is None:
        return (src.offset(tree.body[0].end_lineno + 1, 0) if has_doc else 0), line
    return src.offset(last.end_lineno + 1, 0), line.replace("\n", "  # noqa: E402\n") if code_above else line


def fix_error_text(text: str) -> tuple[str, int]:
    tree = ast.parse(text)
    helper, imported = _helper_name(tree)
    if helper is None:
        return text, 0
    src = _Source(text + ("" if text.endswith("\n") else "\n"))
    edits = [e for call, names in _handlers(tree) for e in _error_edits(call, names, src, helper)]
    if not edits:
        return text, 0
    count = len(set(edits))
    if not imported:
        at, line = _import_line(tree, src, helper)
        edits.append((at, at, line))
    return _apply(src.text, edits), count


class _Normal(ast.NodeTransformer):
    """What a rewrite may not change: everything but string text, ``e``/``str(e)``/``error_text(e)`` and the import."""

    def visit_Constant(self, node: ast.Constant) -> ast.Constant:
        if isinstance(node.value, str):
            return ast.Constant(re.sub(r"\s", "", EMOJI.sub("", node.value.replace("‍", ""))))
        return node

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.JoinedStr:
        self.generic_visit(node)
        node.values = [v for v in node.values if not (isinstance(v, ast.Constant) and v.value == "")]
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.func, ast.Name) and node.func.id in (HELPER, *ALIASES, "str") and len(node.args) == 1 and not node.keywords:
            return node.args[0]
        return node

    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.AST | None:
        if node.module == HELPER_MODULE:
            node.names = [a for a in node.names if a.name != HELPER]
            if not node.names:
                return None
        return node


def _same_shape(old: str, new: str) -> bool:
    def norm(text: str) -> str:
        return ast.dump(_Normal().visit(ast.parse(text)))
    return norm(old) == norm(new)


def _module_path(module: str) -> str:
    return os.path.join(PYTHON_ROOT, *module.split(".")) + ".py"


def _helper_closure() -> set[str]:
    """Files the helper's module imports at load time, directly or not: importing the helper there would be circular."""
    seen: set[str] = set()
    todo = [HELPER_MODULE]
    while todo:
        module = todo.pop()
        for path in (_module_path(module), os.path.join(PYTHON_ROOT, *module.split("."), "__init__.py")):
            if os.path.isfile(path) and os.path.abspath(path) not in seen:
                seen.add(os.path.abspath(path))
                with open(path, encoding="utf-8") as f:
                    body = ast.parse(f.read()).body
                for stmt in body:
                    if isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module and stmt.module.startswith("app"):
                        todo.append(stmt.module)
                        todo += [f"{stmt.module}.{a.name}" for a in stmt.names]
                    elif isinstance(stmt, ast.Import):
                        todo += [a.name for a in stmt.names if a.name.startswith("app")]
                parts = module.split(".")
                todo += [".".join(parts[:i]) for i in range(1, len(parts))]
    return seen


def rewrite(text: str, *, error_text: bool = True) -> tuple[str, int, int]:
    """``text`` rewritten, with the number of emoji texts and exception texts it changed."""
    new, emoji = strip_emoji(text)
    errors = 0
    if error_text:
        new, errors = fix_error_text(new)
    if new != text and not _same_shape(text, new):
        raise ValueError("the rewrite changed more than log text")
    return new, emoji, errors


def _files(paths: list[str]):
    for path in paths:
        if os.path.isdir(path):
            for root, _, names in os.walk(path):
                yield from sorted(os.path.join(root, n) for n in names if n.endswith(".py"))
        else:
            yield path


def main(paths: list[str]) -> int:
    closure = _helper_closure() | KEEPS_ERROR_TEXT
    total = [0, 0, 0]
    failed = 0
    for path in _files(paths):
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read()
        bom = "\ufeff" if text.startswith("\ufeff") else ""
        text = text[len(bom):]
        try:
            new, emoji, errors = rewrite(text, error_text=os.path.abspath(path) not in closure)
        except (SyntaxError, ValueError) as e:
            print(f"skipped {path}: {e}", file=sys.stderr)
            failed += 1
            continue
        if new != text:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(bom + new)
            total[0] += 1
            print(f"{path}: {emoji} emoji texts, {errors} exception texts")
        total[1] += emoji
        total[2] += errors
    print(f"{total[0]} files changed, {total[1]} emoji texts, {total[2]} exception texts, {failed} skipped")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
