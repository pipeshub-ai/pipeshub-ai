"""What goes into the text of a Cypher statement, found by walking the source.

The Neo4j parser keeps cache entries per distinct statement text for the life of the process, and no setting bounds them, so the
set of texts PipesHub can send has to be small and closed: values travel as parameters; only text from a closed set (a literal, a
constant, a label or hint chosen between constants) and path-length bounds (which Cypher cannot parameterise, and which are
clamped) are written into the text.

``violations()`` finds every place where text is built into a statement: an interpolation in a query-looking f-string, an argument of
``"...".format(...)`` or ``"..." % ...`` on one, and a name or call concatenated (``+``) onto one. Each written-in expression must have a
PROVABLY CLOSED provenance, or it is a violation:

  * a literal, or an UPPER_CASE constant (``Collection.APPS.value``);
  * a conditional between closed branches (``" AND x" if flag else ""``: the test does not matter, there are two texts);
  * a local name every assignment of which is closed;
  * a parameter of the enclosing function when EVERY call site in the application passes a closed argument (or the default is closed,
    where the call leaves it out). A parameter nothing in the application calls is unknown, so it is not closed. A call line that carries
    the note below passes a closed argument;
  * a call of a function defined in the application whose every ``return`` is closed (its parameters resolved the same way), of
    ``clamp_hops`` (a bounded number), or a string method (``.join``, ``.lower`` ...) of closed text;
  * a lookup in a closed container, a closed comprehension, ``for x in <closed>``.

Anything else (an id, a limit, an attribute of a request, a name nothing proves) is a violation, whatever it is called. Paging after
SKIP/LIMIT/OFFSET and path lengths have their own messages. What the analysis cannot see is reported, not trusted: a function reached
only through ``getattr`` or a dispatch table has no visible call sites, so its parameters are not closed. A line that is closed for a
reason this analysis cannot prove carries ``# vocabulary: closed (<reason>)`` on the line of the expression or the line before it: the
reason is read in review, beside the code, and moves with it.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parents[2] / "app" / "services" / "graph_db"
APP = Path(__file__).resolve().parents[2] / "app"
LISTING = Path(__file__).with_name("query_vocabulary.json")
FILES = [
    "neo4j/neo4j_provider.py", "neo4j/kh_scope.py", "neo4j/permission_scopes.py", "neo4j/permission_stamps.py",
    "entity_index_queries.py", "vector_membership_queries.py", "../../modules/named_entities/graph_ops.py",
]
CYPHERISH = re.compile(r"\b(MATCH|RETURN|MERGE|UNWIND|CREATE|DELETE|WHERE|SET|ORDER BY|AND|CALL|OPTIONAL|SKIP|LIMIT|OFFSET)\b")
PATH_BOUND = re.compile(r"(\*\d*\.\.|\{\d*,|\.\.|\*)$")
# A member of a class of constants: ``CollectionNames.APPS.value``, ``MimeTypes.FOLDER.value``, ``Neo4jRelationshipType.IN.value`` (a CamelCase class, an UPPER_CASE member).
ENUM_MEMBER = re.compile(r"^[A-Z][A-Za-z0-9]*[a-z][A-Za-z0-9]*(\.[A-Z][A-Z0-9_]*)+(\.value|\.name)?$")
PAGING = re.compile(r"\b(SKIP|LIMIT|OFFSET)\s+$")
CONSTANT = re.compile(r"^(self\.|cls\.)?_*[A-Z][A-Z0-9_]*(\.[A-Z_][A-Z0-9_]*)*(\.value)?$|^(Collection|Neo4j)[A-Za-z]*\.[A-Z_]+(\.value)?$")
PRAGMA = re.compile(r"#\s*vocabulary:\s*closed\s*\(\s*(?P<reason>[^)\s][^)]*)\)")
BARE_PRAGMA = re.compile(r"#\s*vocabulary:\s*closed\b(?!\s*\(\s*[^)\s])")  # `closed` with no reason (or an empty one)
# Open: that function is being rewritten elsewhere; not checked, tracked by a strict xfail.
OPEN_FOR_NQ = {"get_records_by_status"}
# Calls whose result is closed by construction: a number bounded to a small range.
BOUNDED_CALLS = {"clamp_hops"}
# String methods that map closed text to closed text (an argument must be closed too).
STR_METHODS = {"join", "lower", "upper", "strip", "lstrip", "rstrip", "replace", "format", "removeprefix", "removesuffix", "title", "casefold"}
# Builtins that map closed values to closed values.
# Methods of a container that return its members (``TABLE.items()``, ``TABLE.get(k)``): closed when the container is.
CONTAINER_METHODS = {"items", "keys", "values", "get", "copy", "pop", "setdefault"}
PURE_CALLS = {"MappingProxyType", "str", "sorted", "tuple", "list", "set", "frozenset", "dict", "len", "min", "max", "repr", "reversed", "zip", "enumerate", "range"}

_MAX_DEPTH = 40
# Whether callers and helpers are looked for in the whole application (the real scan) or only in the files under test (a test's own source).
WHOLE_APP = True


def _walk(tree: ast.AST) -> Iterator[tuple[ast.AST, ast.AST | None]]:
    """(node, enclosing function node or None) for every node."""
    def go(node: ast.AST, fn: ast.AST | None) -> Iterator[tuple[ast.AST, ast.AST | None]]:
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            yield child, inner
            yield from go(child, inner)
    yield from go(tree, None)


# ---- the application's source, read once -------------------------------------------------------------------------------------------


@cache
def _texts() -> dict[Path, str]:
    return {p: p.read_text(encoding="utf-8-sig", errors="replace") for p in sorted(APP.rglob("*.py"))}


def _text(path: Path) -> str:
    return _texts().get(path) or path.read_text(encoding="utf-8-sig")


@cache
def _app_tree(path: Path) -> ast.Module | None:
    try:
        return ast.parse(_text(path))
    except SyntaxError:
        return None


def _tree(path: Path) -> ast.Module | None:
    """The parsed file: kept for the application's files, read fresh for any other (a test's own source changes under one path)."""
    if path in _texts():
        return _app_tree(path)
    try:
        return ast.parse(_text(path))
    except SyntaxError:
        return None


def _hit_lines(text: str, name: str, *, call: bool) -> list[int]:
    """Line numbers where ``name(`` is called (``call``) or ``def name(`` is defined: one regex pass, no parsing."""
    pattern = re.compile(rf"(?<![\w])def\s+{re.escape(name)}\s*\(" if not call else rf"(?<![\w]){re.escape(name)}\s*\(")
    lines: set[int] = set()
    line, at = 1, 0
    for m in pattern.finditer(text):  # matches come in order: count only the newlines since the last one
        line += text.count("\n", at, m.start())
        at = m.start()
        lines.add(line)
    return sorted(lines)


def _covering(body: list[ast.stmt], lines: list[int]) -> list[ast.stmt]:
    """The smallest statements (a function or a class-level statement) that contain a hit line: a class is entered, a function is not."""
    out: list[ast.stmt] = []
    for stmt in body:
        end = getattr(stmt, "end_lineno", stmt.lineno)
        if not any(stmt.lineno <= line <= end for line in lines):
            continue
        if isinstance(stmt, ast.ClassDef):
            out.extend(_covering(stmt.body, lines))
        elif isinstance(stmt, (ast.If, ast.Try, ast.With)) and not isinstance(stmt, ast.FunctionDef):
            inner = [x for field in ("body", "orelse", "finalbody") for x in getattr(stmt, field, [])]
            out.extend(_covering(inner, lines) or [stmt])
        else:
            out.append(stmt)
    return out


@cache
def _search_paths() -> list[Path]:
    """The files whose calls and definitions can prove a parameter or a helper closed: the files under test, then (WHOLE_APP) the application."""
    scanned = [(ROOT / name).resolve() for name in FILES]
    return list(dict.fromkeys([*scanned, *sorted(ROOT.rglob("*.py")), *(_texts() if WHOLE_APP else ())]))


def _calls_in(path: Path, name: str) -> list[tuple[ast.Call, ast.AST | None]]:
    """Every call of ``name`` in a file. Only the statements that mention it are walked."""
    lines = _hit_lines(_text(path), name, call=True)
    tree = _tree(path)
    if not lines or tree is None:
        return []
    found: list[tuple[ast.Call, ast.AST | None]] = []
    for stmt in _covering(tree.body, lines):
        for node, fn in _walk(ast.Module(body=[stmt], type_ignores=[])):
            if isinstance(node, ast.Call) and ((isinstance(node.func, ast.Name) and node.func.id == name) or (isinstance(node.func, ast.Attribute) and node.func.attr == name)):
                found.append((node, fn))
    return found


@cache
def _calls_of(name: str) -> list[tuple[ast.Call, ast.AST | None, Path]]:
    """Every call of a function or method called ``name`` (a call through ``getattr`` is not seen)."""
    # ``name(`` as a plain substring first (C speed over the whole application), then the exact pattern in the few files that have it
    return [(call, fn, path) for path in _search_paths() if f"{name}(" in _text(path) for call, fn in _calls_in(path, name)]


@cache
def _def_paths() -> dict[str, list[Path]]:
    """Function name -> the application files that define it (one pass over the text, no parsing)."""
    index: dict[str, list[Path]] = {}
    for path, text in _texts().items():
        for m in re.finditer(r"^\s*(?:async\s+)?def\s+(\w+)\(", text, re.M):
            index.setdefault(m.group(1), []).append(path)
    return index


@cache
def _defs_of(name: str) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]]:
    found: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path]] = []
    scanned = [(ROOT / n).resolve() for n in FILES]
    candidates = dict.fromkeys([*(_def_paths().get(name, []) if WHOLE_APP else []), *(p for p in scanned if f"def {name}" in _text(p))])
    for path in candidates:
        lines = _hit_lines(_text(path), name, call=False)
        tree = _tree(path)
        if not lines or tree is None:
            continue
        for stmt in _covering(tree.body, lines):
            found.extend((n, path) for n in ast.walk(stmt) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    return found


# ---- the closed-provenance analysis -------------------------------------------------------------------------------------------------


@cache
def _enclosing(tree: ast.Module) -> dict[int, ast.AST | None]:
    """function node (by id) -> the function it is defined in (None for a top-level one or a method)."""
    parents: dict[int, ast.AST | None] = {}

    def go(node: ast.AST, current: ast.AST | None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                parents[id(child)] = current
                go(child, child)
            else:
                go(child, current)

    go(tree, None)
    return parents


class _Scope:
    """Where an expression is read: the file's tree, its enclosing function (None at module level) and what is already assumed closed."""

    def __init__(self, tree: ast.Module, fn: ast.AST | None, assumed: frozenset[str] = frozenset()) -> None:
        self.tree, self.fn, self.assumed = tree, fn, assumed

    def with_assumed(self, names: set[str]) -> _Scope:
        return _Scope(self.tree, self.fn, self.assumed | frozenset(names))

    def outer(self) -> _Scope | None:
        """The scope of the function this one is defined in (a closure reads the names of its enclosing function)."""
        if self.fn is None:
            return None
        parent = _enclosing(self.tree).get(id(self.fn))
        return _Scope(self.tree, parent, self.assumed) if parent is not None else None


def _targets(target: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}


def _writes(scope_node: ast.AST | None, name: str) -> list[ast.AST | None]:
    return [value for value, _loops in _writes_loops(scope_node, name)]


def _writes_loops(scope_node: ast.AST | None, name: str) -> list[tuple[ast.AST | None, tuple[ast.AST, ...]]]:
    return _write_index(scope_node).get(name, []) if scope_node is not None else []


@cache
def _write_index(scope_node: ast.AST) -> dict[str, list[tuple[ast.AST | None, tuple[ast.AST, ...]]]]:
    """Every write in a function or module, by name, found in one walk, with the loops each sits in (a write nothing here proves closed is None)."""
    out: dict[str, list[tuple[ast.AST | None, tuple[ast.AST, ...]]]] = {}
    body = scope_node.body if isinstance(scope_node, ast.Module) else scope_node
    root = body if not isinstance(body, list) else ast.Module(body=body, type_ignores=[])

    def go(node: ast.AST, loops: tuple[ast.AST, ...]) -> None:
        for name, value in _writes_of(node):
            out.setdefault(name, []).append((value, loops))
        inner = (*loops, node) if isinstance(node, (ast.For, ast.AsyncFor, ast.While)) else loops
        for child in ast.iter_child_nodes(node):
            go(child, inner)

    go(root, ())
    return out


_MUTATORS_ONE = {"append", "add", "appendleft"}
_MUTATORS_MANY = {"extend", "update", "extendleft"}


def _writes_of(n: ast.AST) -> list[tuple[str, ast.AST | None]]:
    out: list[tuple[str, ast.AST | None]] = []
    if isinstance(n, ast.Assign):
        for t in n.targets:
            # ``a, b = value``: each name is a member of ``value``, closed when the whole is (a subscript or attribute target is a write we cannot follow)
            plain = isinstance(t, (ast.Name, ast.Tuple, ast.List))
            out.extend((name, n.value if plain else None) for name in _targets(t))
    elif isinstance(n, ast.AnnAssign):
        out.extend((name, n.value if isinstance(n.target, ast.Name) and n.value is not None else None) for name in _targets(n.target))
    elif isinstance(n, ast.AugAssign):
        out.extend((name, ast.BinOp(left=n.target, op=n.op, right=n.value)) for name in _targets(n.target))  # ``x += y``: closed when x and y are
    elif isinstance(n, ast.NamedExpr):
        out.extend((name, n.value) for name in _targets(n.target))
    elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
        out.extend((name, ast.Call(func=ast.Name(id="__iter_of__", ctx=ast.Load()), args=[n.iter], keywords=[])) for name in _targets(n.target))
    elif isinstance(n, (ast.With, ast.AsyncWith)):
        out.extend((name, None) for i in n.items if i.optional_vars is not None for name in _targets(i.optional_vars))
    elif isinstance(n, ast.ExceptHandler) and n.name:
        out.append((n.name, None))
    elif isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:  # ``case x:`` / ``case [*x]:`` capture whatever was matched
        out.append((n.name, None))
    elif isinstance(n, ast.MatchMapping) and n.rest:
        out.append((n.rest, None))
    elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.args:
        # ``parts.append(x)`` / ``parts.extend(xs)`` / ``d.update(other)``: the container now holds what was put in it
        if n.func.attr in _MUTATORS_ONE:
            out.append((n.func.value.id, n.args[-1]))
        elif n.func.attr in _MUTATORS_MANY:
            out.append((n.func.value.id, ast.Call(func=ast.Name(id="__iter_of__", ctx=ast.Load()), args=[n.args[0]], keywords=[])))
        elif n.func.attr == "insert" and len(n.args) > 1:
            out.append((n.func.value.id, n.args[1]))
    return out


def _params(fn: ast.AST | None) -> list[str]:
    if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return []
    a = fn.args
    return [x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs)] + ([a.vararg.arg] if a.vararg else []) + ([a.kwarg.arg] if a.kwarg else [])


def _closed(expr: ast.AST | None, scope: _Scope, seen: frozenset[Any], depth: int = 0) -> bool:
    """Whether ``expr`` can only take values from a closed set, by the rules in the module docstring."""
    if expr is None or depth > _MAX_DEPTH:
        return False

    def go(e: ast.AST | None, s: _Scope = scope) -> bool:
        return _closed(e, s, seen, depth + 1)

    if isinstance(expr, ast.Constant):
        return True
    if isinstance(expr, ast.JoinedStr):
        return all(go(v) for v in expr.values)
    if isinstance(expr, ast.FormattedValue):
        return go(expr.value) and (expr.format_spec is None or go(expr.format_spec))
    if isinstance(expr, ast.IfExp):
        return go(expr.body) and go(expr.orelse)  # the test only chooses between two closed texts
    if isinstance(expr, ast.BoolOp):
        return all(go(v) for v in expr.values)
    if isinstance(expr, ast.BinOp):
        return go(expr.left) and go(expr.right)
    if isinstance(expr, ast.UnaryOp):
        return go(expr.operand)
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return all(go(e) for e in expr.elts)
    if isinstance(expr, ast.Dict):
        return all(go(k) for k in expr.keys if k is not None) and all(go(v) for v in expr.values)
    if isinstance(expr, ast.Subscript):
        return go(expr.value)  # a lookup in a closed container returns one of its (closed) members
    if isinstance(expr, ast.Starred):
        return go(expr.value)
    if isinstance(expr, (ast.ListComp, ast.GeneratorExp, ast.SetComp)):
        names: set[str] = set()
        inner = scope
        for gen in expr.generators:
            if not go(gen.iter, inner):
                return False
            names |= _targets(gen.target)
            inner = inner.with_assumed(names)
        return go(expr.elt, inner)
    if isinstance(expr, ast.Attribute):
        text = ast.unparse(expr)
        if ENUM_MEMBER.match(text):
            return True  # ``CollectionNames.APPS.value``: an enum member of the constants package
        if CONSTANT.match(text) and isinstance(expr.value, ast.Name) and expr.value.id in ("self", "cls"):
            return _closed_class_constant(expr.attr, scope, seen, depth)  # ``self._LIMIT``: bound once in a class body
        if CONSTANT.match(text):
            return go(expr.value) if not isinstance(expr.value, ast.Name) else _closed_constant(expr.attr if expr.value.id[:1].isupper() else expr.value.id, scope, seen, depth)
        return expr.attr in ("value", "name") and go(expr.value)  # ``Kind.X.value`` is covered above; ``<closed>.value`` stays closed
    if isinstance(expr, ast.Name):
        return _closed_name(expr.id, scope, seen, depth)
    if isinstance(expr, ast.Call):
        return _closed_call(expr, scope, seen, depth)
    return False


def _mentions(node: ast.AST | None, name: str) -> bool:
    return node is not None and any(isinstance(x, ast.Name) and x.id == name for x in ast.walk(node))


def _finite_closed_loop(loop: ast.AST, scope: _Scope, seen: frozenset[Any], depth: int) -> bool:
    """A ``for`` over a closed, finite iterable (a literal, a closed table, ``range`` of closed bounds); a ``while`` is never one."""
    return isinstance(loop, (ast.For, ast.AsyncFor)) and _closed(loop.iter, scope, seen, depth + 1)


_MUTATION = re.compile(r"\b{name}\s*(?:\[[^\]\n]*\]\s*(?:\+|\-|\|)?=(?!=)|(?:\+|\||\-)=|\.(?:append|extend|update|add|insert|pop|popitem|clear|remove|discard|setdefault|appendleft|extendleft)\()")


@cache
def _module_binding(path: Path | None, name: str) -> tuple[bool, ast.AST | None]:
    """(bound exactly once at module level, that value) for an UPPER_CASE name in the file at ``path`` or, failing that, in the application."""
    paths = [path] if path is not None else []
    for p in dict.fromkeys([*paths, *(_def_paths_for_constant(name))]):
        tree = _tree(p)
        if tree is None:
            continue
        found = [n for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and name in _targets_of_stmt(n)]
        if not found:
            continue
        text = _text(p)
        mutated = bool(re.search(_MUTATION.pattern.replace("{name}", re.escape(name)), text)) or _declared_global(tree, name)
        once = len(found) == 1 and isinstance(found[0], (ast.Assign, ast.AnnAssign)) and not mutated
        value = found[0].value if isinstance(found[0], (ast.Assign, ast.AnnAssign)) else None
        return once, value
    return False, None


# What the analysis asks of a whole module, worked out once per tree: its source text (``ast.unparse`` of a 30,000-line provider is seconds) and the
# names some function declares ``global``. Asked again for every constant and class attribute a statement names, these were the scan's whole cost. The
# tree is kept beside its facts, so its id cannot be taken by another tree.
_MODULE_FACTS: dict[int, tuple[ast.Module, str, frozenset[str]]] = {}


def _module_facts(tree: ast.Module) -> tuple[str, frozenset[str]]:
    hit = _MODULE_FACTS.get(id(tree))
    if hit is None or hit[0] is not tree:
        globals_ = frozenset(name for n in ast.walk(tree) if isinstance(n, ast.Global) for name in n.names)
        hit = _MODULE_FACTS[id(tree)] = (tree, ast.unparse(tree), globals_)
    return hit[1], hit[2]


def _declared_global(tree: ast.Module, name: str) -> bool:
    """Whether some function declares ``global NAME`` (so it can rebind the module-level name)."""
    return name in _module_facts(tree)[1]


def _targets_of_stmt(n: ast.AST) -> set[str]:
    if isinstance(n, ast.Assign):
        return {x for t in n.targets for x in _targets(t)}
    return _targets(n.target) if isinstance(n, (ast.AnnAssign, ast.AugAssign)) else set()


@cache
def _def_paths_for_constant(name: str) -> tuple[Path, ...]:
    return tuple(p for p, text in _texts().items() if re.search(rf"^{re.escape(name)}\s*(?::[^=\n]+)?=", text, re.M))


def _closed_class_constant(attr: str, scope: _Scope, seen: frozenset[Any], depth: int) -> bool:
    """``self.ATTR``: assigned exactly once in a class body of this file, to a closed expression, and never reassigned through an instance or the class."""
    classes = [c for c in ast.walk(scope.tree) if isinstance(c, ast.ClassDef)]
    found = [n for c in classes for n in c.body if isinstance(n, (ast.Assign, ast.AnnAssign)) and attr in _targets_of_stmt(n)]
    src = _module_facts(scope.tree)[0]
    rebound = bool(re.search(rf"\b(?:self|cls|\w+)\.{re.escape(attr)}\s*(?:[+\-|]?=(?!=)|\.(?:append|extend|update|add|pop|clear)\()", src))
    if not found and not rebound:
        # defined on a base class in another file: exactly one class-body definition in the whole application
        defs = [(path, m) for path, text in _texts().items() for m in re.finditer(rf"^    {re.escape(attr)}\s*(?::[^=\n]+)?=\s*(?P<rhs>[^\n#]+)", text, re.M)]
        if len(defs) != 1:
            return False
        try:
            value = ast.parse(defs[0][1].group("rhs").strip(), mode="eval").body
        except SyntaxError:
            return False
        return _closed(value, _Scope(scope.tree, None), seen | {("cls", attr)}, depth + 1)
    if len(found) != 1 or rebound:
        return False
    key = ("cls", attr)
    return key not in seen and _closed(found[0].value, _Scope(scope.tree, None), seen | {key}, depth + 1)


def _closed_constant(name: str, scope: _Scope, seen: frozenset[Any], depth: int) -> bool:
    """An UPPER_CASE name is closed when it is bound ONCE at module level to a closed expression and nothing rebinds or mutates it. An imported
    one is looked up where it is defined; one that cannot be found is not closed."""
    key = ("const", name)
    if key in seen:
        return False
    once, value = _module_binding_in(scope, name)
    return once and _closed(value, _Scope(scope.tree, None), seen | {key}, depth + 1)


def _module_binding_in(scope: _Scope, name: str) -> tuple[bool, ast.AST | None]:
    local = [n for n in scope.tree.body if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and name in _targets_of_stmt(n)]
    if local:  # defined in this very file: its text is not necessarily an application file (a probe's source), so check it directly
        src = _module_facts(scope.tree)[0]
        mutated = bool(re.search(_MUTATION.pattern.replace("{name}", re.escape(name)), src)) or _declared_global(scope.tree, name)
        once = len(local) == 1 and isinstance(local[0], (ast.Assign, ast.AnnAssign)) and not mutated
        return once, (local[0].value if isinstance(local[0], (ast.Assign, ast.AnnAssign)) else None)
    # ``from module import NAME as ALIAS``: the alias is the constant, looked up under the name it has where it is defined
    original = next((a.name for n in scope.tree.body if isinstance(n, ast.ImportFrom) for a in n.names if (a.asname or a.name) == name and a.asname), name)
    return _module_binding(None, original)


def _closed_name(name: str, scope: _Scope, seen: frozenset[Any], depth: int) -> bool:
    if name in scope.assumed or name in ("None", "True", "False"):
        return True
    if CONSTANT.match(name) and not _writes(scope.fn, name):
        return _closed_constant(name, scope, seen, depth)
    key = ("name", id(scope.fn), name)
    if key in seen:
        return False  # defined by itself, or by a name that is defined by it: nothing outside proves it (a loop over a closed set is handled below)
    seen = seen | {key}
    in_fn = _writes_loops(scope.fn, name)
    if in_fn:
        for value, loops in in_fn:
            if _closed_write(value, scope, seen, depth):
                continue  # closed without help from itself (``depth = clamp_hops(depth)``: bounded whatever it was)
            # ``s += x`` / ``s = s + x``: the text grows with each pass, so it is closed only when every loop around it runs over a closed finite set
            if _mentions(value, name) and loops and all(_finite_closed_loop(loop, scope, seen, depth) for loop in loops) \
                    and _closed_write(value, scope.with_assumed({name}), seen, depth):
                continue
            return False
        return True
    if name in _params(scope.fn):
        return _closed_param(scope.fn, name, seen, depth, scope)
    outer = scope.outer()
    if outer is not None:  # a closure: the name belongs to the function around it
        return _closed_name(name, outer, seen, depth)
    module = _writes(scope.tree, name)  # a module-level name
    return bool(module) and all(_closed_write(w, _Scope(scope.tree, None, scope.assumed), seen, depth) for w in module)


def _closed_write(value: ast.AST | None, scope: _Scope, seen: frozenset[Any], depth: int) -> bool:
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "__iter_of__":
        return _closed(value.args[0], scope, seen, depth + 1)  # ``for x in <closed>``: every x is a member
    return _closed(value, scope, seen, depth + 1)


def _closed_param(fn: ast.AST | None, name: str, seen: frozenset[Any], depth: int, scope: _Scope) -> bool:
    """A parameter is closed when every call of the function in the application passes a closed argument for it."""
    assert isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
    if ("param", id(fn), name) in seen:
        return True  # being proved already (a function that passes its own parameter on)
    seen = seen | {("param", id(fn), name)}
    args = fn.args
    positional = [a.arg for a in (*args.posonlyargs, *args.args)]
    posonly = {a.arg for a in args.posonlyargs}
    if args.vararg and args.vararg.arg == name or args.kwarg and args.kwarg.arg == name:
        return False
    # the default, where a call leaves the argument out
    defaults: dict[str, ast.AST | None] = {
        **dict(zip(reversed(positional), reversed(args.defaults), strict=False)),
        **dict(zip((a.arg for a in args.kwonlyargs), args.kw_defaults, strict=True)),
    }
    calls = _calls_of(fn.name)
    if not calls:
        return False
    checked = False
    # A default is the expression written where the function is defined: the tree of the scope that reads the parameter, and the function
    # around it when it is nested.
    default_scope = scope.outer() or _Scope(scope.tree, None)
    skippable = _is_plain(fn, scope.tree)
    for call, caller, path in calls:
        if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
            return False
        is_method = bool(positional) and positional[0] in ("self", "cls") and isinstance(call.func, ast.Attribute) and not _is_static(fn)
        # ``obj.f(x)`` binds the receiver; ``C.f(obj, x)`` passes it as the first argument. Whether a receiver holds a class is not something
        # the scan can decide (an alias, an import, a match capture, a conditional, a helper's return all can), so every receiver is read both
        # ways but ``self`` or ``super()`` inside a plain instance method (``_holds_an_instance``). Every reading that fits is checked: the
        # parameter is closed only if each of them passes it closed. A staticmethod binds nothing, whatever its first parameter is called.
        receiver = call.func.value if is_method else None  # type: ignore[attr-defined]
        readings = (0,) if not is_method else (1,) if _holds_an_instance(receiver, caller, _tree(path)) else (1, 0)
        fits = [o for o in readings if _binds(call, fn, o)]
        if not fits:
            if skippable:
                continue  # a call by the same name of another function: no reading of its arguments fits this plain signature
            return False  # a signature the scan does not take at its word, and no reading fits: what the call passes is unknown
        call_scope = _Scope(_tree(path) or ast.Module(body=[], type_ignores=[]), caller)
        for offset in fits:
            passed: ast.AST | None = None
            if name in positional and positional.index(name) - offset >= 0 and positional.index(name) - offset < len(call.args):
                passed = call.args[positional.index(name) - offset]
            elif name not in posonly:
                passed = next((k.value for k in call.keywords if k.arg == name), None)
            if _hands_on_unchanged(call, caller, fn, name, passed):
                continue  # an override passing this parameter on to the method it overrides: its callers are among these calls
            checked = True
            if passed is not None:
                if not _closed(passed, call_scope, seen, depth + 1) and not _has_pragma(_text(path).splitlines(), call.lineno):
                    return False
            elif defaults.get(name) is None or not _closed(defaults[name], default_scope, seen, depth + 1):
                return False
    return checked  # nothing that could bind to it calls it, or only hand-ons: nothing outside them passes a value, so nothing proves it


def _is_static(fn: ast.AST) -> bool:
    return any(isinstance(d, ast.Name) and d.id == "staticmethod" for d in getattr(fn, "decorator_list", []))


@cache
def _owning_classes(tree: ast.Module) -> dict[tuple[int, int], ast.ClassDef]:
    """For each statement directly in a class body (compound statements flattened), by its place (line, column): that class. Found once per
    module. Keyed by place, not ``id``: a file outside the application is parsed again for each reader, so its nodes are not the same objects."""
    return {(stmt.lineno, stmt.col_offset): node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) for stmt in _flatten(node.body)}


@cache
def _functions_by_place(tree: ast.Module) -> dict[tuple[int, int], ast.FunctionDef | ast.AsyncFunctionDef]:
    return {(n.lineno, n.col_offset): n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _holds_an_instance(receiver: ast.AST | None, caller: ast.AST | None, tree: ast.Module | None) -> bool:
    """``self`` or ``super()`` read in an instance method: a function defined in a class body whose first parameter is ``self``, not a
    ``staticmethod`` or ``classmethod``, that never rebinds ``self`` (in a closure either); or in a closure inside such a method that does
    not take a ``self`` of its own. Anything else (a ``self`` parameter of a plain function, ``super()`` in a classmethod, a rebound ``self``)
    may hold a class. Not covered: a method of a metaclass, whose instances are classes."""
    is_self = isinstance(receiver, ast.Name) and receiver.id == "self"
    is_super = isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Name) and receiver.func.id == "super"
    if not (is_self or is_super) or tree is None:
        return False
    owner = _functions_by_place(tree).get((caller.lineno, caller.col_offset)) if isinstance(caller, (ast.FunctionDef, ast.AsyncFunctionDef)) else None
    while isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)) and "self" not in _params(owner) and not is_super:
        owner = _enclosing(tree).get(id(owner))  # a closure reads the self of the method around it
    if not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)) or (owner.lineno, owner.col_offset) not in _owning_classes(tree):
        return False
    first = [a.arg for a in (*owner.args.posonlyargs, *owner.args.args)][:1]
    if first != ["self"] or any(isinstance(d, ast.Name) and d.id in BUILTIN_PRESERVING for d in owner.decorator_list):
        return False
    return not _writes_loops(owner, "self")


# A call is set aside as "another function's" only for a PLAIN function, whose signature is what its ``def`` says: no positional-only,
# ``*args`` or ``**kwargs`` parameter; no decorator but ``staticmethod``, ``classmethod`` and the three of ``typing`` / ``abc`` that
# change nothing (``override``, ``final``, ``abstractmethod``), each bound exactly once, by its import at the top of the file; and the
# function's own name never bound again where it is defined, at the top level or in a class body (``f = g(f)``, ``f: T = g(f)``, ``wrapped = g(f);
# f = wrapped``, a lambda, an import), nor named by a ``global`` or ``nonlocal``. Any other function keeps every call, and an unfit call leaves
# its parameters unproven.
BUILTIN_PRESERVING = {"staticmethod", "classmethod"}
TYPING_PRESERVING = {"override": ("typing", "typing_extensions"), "final": ("typing", "typing_extensions"), "abstractmethod": ("abc",)}


def _top_level_statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """The statements that run when a module or a class body runs: not the bodies of functions."""
    for stmt in body:
        yield stmt
        if isinstance(stmt, ast.ClassDef):
            yield from _top_level_statements(stmt.body)
        elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.With, ast.AsyncWith)):
            for field in ("body", "orelse", "finalbody"):
                yield from _top_level_statements(getattr(stmt, field, []) or [])
            for handler in getattr(stmt, "handlers", []) or []:
                yield from _top_level_statements(handler.body)
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                yield from _top_level_statements(case.body)


def _flatten(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """The statements of one scope: its own, and those of the compound statements in it (``if``, ``for``, ``try``, ``with``, ``match``), not of a nested
    function or class."""
    for stmt in body:
        yield stmt
        if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar, ast.With, ast.AsyncWith)):
            for field in ("body", "orelse", "finalbody"):
                yield from _flatten(getattr(stmt, field, []) or [])
            for handler in getattr(stmt, "handlers", []) or []:
                yield from _flatten(handler.body)
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                yield from _flatten(case.body)


@cache
def _class_body_statements(tree: ast.Module) -> tuple[ast.stmt, ...]:
    """The statements of every class body in the file, wherever the class is defined (in a function or a method too), found once per module."""
    return tuple(stmt for node in ast.walk(tree) if isinstance(node, ast.ClassDef) for stmt in _flatten(node.body))


@cache
def _defining_bodies(tree: ast.Module) -> dict[int, list[ast.stmt]]:
    """For each function or class statement of the file (by ``id``), the body of the scope that defines it, found once per module."""
    out: dict[int, list[ast.stmt]] = {}
    for body in _scope_bodies(tree):
        for stmt in _flatten(body):
            out.setdefault(id(stmt), body)
    return out


@cache
def _redefined_names(tree: ast.Module) -> frozenset[str]:
    """The names some scope of the file defines by ``def`` or ``class`` more than once, found once per module (one pass over each scope)."""
    twice: set[str] = set()
    for body in _scope_bodies(tree):
        seen: set[str] = set()
        for stmt in _flatten(body):
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if stmt.name in seen:
                    twice.add(stmt.name)
                seen.add(stmt.name)
    return frozenset(twice)


def _scope_bodies(tree: ast.Module) -> Iterator[list[ast.stmt]]:
    """The body of the module, of every class and of every function: the statements of one scope, compound statements flattened by the caller."""
    yield tree.body
    for node in ast.walk(tree):  # a class or function body is a scope too, wherever it is defined (in a function, a method, a class)
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node.body


def _bound_names(stmt: ast.stmt) -> frozenset[str]:
    """The names ``stmt`` binds by itself: an assignment, an import, a loop or ``with`` target, a ``match`` capture, a walrus in its own expressions (the whole
    of a simple statement, the header of a compound one); not what a compound statement contains."""
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        return frozenset((a.asname or a.name.split(".")[0]) for a in stmt.names)
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return frozenset()
    names: set[str] = set()
    parts: list[ast.AST] = []
    if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
        parts = [*(stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target])]
    elif isinstance(stmt, (ast.For, ast.AsyncFor)):
        parts = [stmt.target]
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        parts = [i.optional_vars for i in stmt.items if i.optional_vars is not None]
    elif isinstance(stmt, ast.Match):  # ``case name``, ``case [*name]``, ``case {**name}``, ``case P() as name``
        for case in stmt.cases:
            for n in ast.walk(case.pattern):
                if isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
                    names.add(n.name)
                elif isinstance(n, ast.MatchMapping) and n.rest:
                    names.add(n.rest)
    names.update(n.id for part in parts for n in ast.walk(part) if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)))
    own = {ast.If: ("test",), ast.While: ("test",), ast.For: ("iter",), ast.AsyncFor: ("iter",), ast.Match: ("subject",)}.get(type(stmt))
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        exprs: list[ast.AST] = [i.context_expr for i in stmt.items]
    elif own:
        exprs = [getattr(stmt, f) for f in own]
    elif isinstance(stmt, (ast.Try, ast.TryStar)):
        exprs = []
    else:
        exprs = [stmt]
    names.update(n.target.id for e in exprs for n in ast.walk(e) if isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name))
    return frozenset(names)


def _binds_name(stmt: ast.stmt, name: str) -> bool:
    return name in _bound_names(stmt)


@cache
def _module_level_walrus_names(tree: ast.Module) -> frozenset[str]:
    """The names bound by an assignment expression (``:=``) anywhere in the file that is not in a function or lambda body: in a statement, a decorator, a
    default, a class base, a ``case`` guard, an ``except`` type, a comprehension (which binds in the scope around it). One walk, once per module."""
    names: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            # the body runs later, in a scope of its own; the decorators, defaults and annotations run where the def is
            parts: list[ast.AST] = [*getattr(node, "decorator_list", []), *node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
            if not isinstance(node, ast.Lambda) and node.returns is not None:
                parts.append(node.returns)
        else:
            parts = list(ast.iter_child_nodes(node))
        for part in parts:
            visit(part)

    visit(tree)
    return frozenset(names)


@cache
def _names_bound_at_the_top(tree: ast.Module) -> frozenset[str]:
    """The names bound by the statements of the module and of every class body in the file, and by a walrus anywhere outside a function body, found once
    per module."""
    bound = {n for stmt in (*_top_level_statements(tree.body), *_class_body_statements(tree)) for n in _bound_names(stmt)}
    return frozenset(bound | _module_level_walrus_names(tree))


_ATTRIBUTE_STORE = re.compile(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*(?::[^=\n]+)?=(?!=)")
_SETATTR = re.compile(r"\bsetattr\(\s*([A-Za-z_]\w*)\s*,\s*[\"']([A-Za-z_]\w*)[\"']")


@cache
def _attribute_rebinds() -> frozenset[tuple[str, str]]:
    """(name, attribute) for every ``name.attribute = ...`` and ``setattr(name, "attribute", ...)`` in the searched files: one pass per file."""
    return frozenset(m.groups() for p in _search_paths() for pattern in (_ATTRIBUTE_STORE, _SETATTR) for m in pattern.finditer(_text(p)))


@cache
def _is_plain(fn: ast.AST, tree: ast.Module) -> bool:
    assert isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
    args = fn.args
    if args.posonlyargs or args.vararg or args.kwarg:
        return False
    owner = _owning_classes(tree).get((fn.lineno, fn.col_offset))
    if owner is not None:
        # A method is read at its word only when a call binds its first parameter as Python does: ``self``, or ``cls`` (a classmethod),
        # or nothing (a staticmethod). And only when its own class does not rebind it: a class decorator (``dataclass`` aside), ``self.f = ...``
        # in the class, or ``Class.f = ...`` / ``setattr(Class, "f", ...)`` in a searched file. A rewrap from another file through a helper or a
        # base class's ``__init_subclass__`` is not seen; the wrappers in use take ``(self, *args, **kwargs)``, so calls still bind as the def says.
        first = [a.arg for a in args.args][:1]
        if not _is_static(fn) and first not in (["self"], ["cls"]):
            return False
        if any(not (isinstance(d, (ast.Name, ast.Attribute, ast.Call)) and "dataclass" in ast.unparse(d)) for d in owner.decorator_list):
            return False
        if any(isinstance(t, ast.Attribute) and t.attr == fn.name and isinstance(t.value, ast.Name) and t.value.id == "self"
               for n in ast.walk(owner) if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign))
               for t in (n.targets if isinstance(n, ast.Assign) else [n.target])):
            return False
        if (owner.name, fn.name) in _attribute_rebinds():
            return False
    defining = _defining_bodies(tree).get(id(fn), tree.body)
    # An assignment, a lambda, an import binding the name where the function is defined, or at the top of the file or in a class body (callers
    # find a function by its name from any scope, and a module-level or class-level rebind is read by them); and a ``global`` or ``nonlocal``
    # naming it, which rebinds it from inside another function. Any scope at all would flag every local of that name (138 violations).
    if fn.name in _names_bound_at_the_top(tree) or any(_binds_name(stmt, fn.name) for stmt in _flatten(defining)):
        return False
    if any(isinstance(n, (ast.Global, ast.Nonlocal)) and fn.name in n.names for n in ast.walk(tree)):
        return False
    if fn.name in _redefined_names(tree):
        return False  # a later ``def`` of the name in one scope is a rebind
    for decorator in fn.decorator_list:
        if not isinstance(decorator, ast.Name):
            return False
        if decorator.id in BUILTIN_PRESERVING:
            if _name_bound_in(tree, decorator.id, None):
                return False
            continue
        modules = TYPING_PRESERVING.get(decorator.id)
        imports = [s for s in tree.body if isinstance(s, ast.ImportFrom) and s.module in (modules or ())
                   and any(a.name == decorator.id and not a.asname for a in s.names)]
        if not modules or len(imports) != 1:
            return False
        # nothing else binds the name anywhere in the file: not an assignment, a definition, a parameter, a second import
        if _name_bound_in(tree, decorator.id, imports[0]):
            return False
    return True


def _signature_shape(f: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[Any, ...]:
    a = f.args
    return ([x.arg for x in a.posonlyargs], [x.arg for x in a.args], len(a.defaults), [x.arg for x in a.kwonlyargs],
            [d is None for d in a.kw_defaults], a.vararg is None, a.kwarg is None)


def _hands_on_unchanged(call: ast.Call, caller: ast.AST | None, fn: ast.FunctionDef | ast.AsyncFunctionDef, name: str,
                        passed: ast.AST | None) -> bool:
    """Whether ``call`` is ``super().f(...)`` in an override of the same name that passes its own ``name`` parameter, unwritten, for the
    same parameter in the same place, with no default of its own (or the same literal). The override is reached only by calls of that name, which are the calls being checked, and they
    bind the same argument to it. Only ``super()`` counts: a function that merely shares the name (a route handler calling a provider
    method) is called by its framework, not by these calls. A parameter taken in another place is not skipped either."""
    via_super = (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Call)
                 and isinstance(call.func.value.func, ast.Name) and call.func.value.func.id == "super")
    if not via_super or not isinstance(passed, ast.Name) or passed.id != name or not isinstance(caller, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    if caller.name != fn.name or caller is fn or _writes_loops(caller, name):
        return False
    # Only an override that every call binds the way it binds ``fn``: one that adds, drops or renames a parameter is called with arguments
    # ``fn`` would not take, so its callers are not among the calls of ``fn``, and its own parameter is judged from its own callers.
    if _signature_shape(caller) != _signature_shape(fn):
        return False

    def place(f: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, int]:
        positional = [a.arg for a in (*f.args.posonlyargs, *f.args.args)]
        if name in positional:
            return ("positional", positional.index(name))
        return ("keyword", 0) if name in (a.arg for a in f.args.kwonlyargs) else ("absent", 0)

    def default(f: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST | None:
        positional = [a.arg for a in (*f.args.posonlyargs, *f.args.args)]
        return {**dict(zip(reversed(positional), reversed(f.args.defaults), strict=False)),
                **{a.arg: d for a, d in zip(f.args.kwonlyargs, f.args.kw_defaults, strict=True) if d is not None}}.get(name)

    # A call that leaves the argument out gets the override's default, not the one checked for ``fn``: the override has none, or the
    # same literal (a name could mean something else where the override is defined).
    own, base = default(caller), default(fn)
    same_default = own is None or (isinstance(own, ast.Constant) and isinstance(base, ast.Constant) and type(own.value) is type(base.value)
                                   and own.value == base.value)
    return place(caller) == place(fn) != ("absent", 0) and same_default


def _name_bound_in(tree: ast.Module, name: str, except_import: ast.stmt | None) -> bool:
    """Whether anything in the file binds ``name`` (an assignment, a definition, a parameter, an import other than ``except_import``), in any scope."""
    for n in ast.walk(tree):
        if ((isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, (ast.Store, ast.Del)))
                or (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name)
                or (isinstance(n, ast.arg) and n.arg == name)
                or (isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name == name)  # ``except E as name``, ``case name``, ``case [*name]``
                or (isinstance(n, ast.MatchMapping) and n.rest == name)
                or (isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names))  # a star import may bind anything
                or (isinstance(n, (ast.Import, ast.ImportFrom)) and n is not except_import
                    and any((a.asname or a.name.split(".")[0]) == name for a in n.names))):
            return True
    return False


def _binds(call: ast.Call, fn: ast.AST, offset: int) -> bool:
    """Whether ``call``'s arguments can bind to ``fn``'s parameters: no more positional arguments than it takes, only keywords it names, and
    every parameter without a default given. Call sites are found by name, so a method of another class with the same name (a
    ``SyncPoint.update_sync_point_if`` beside the provider's) is also found; it passes other arguments and is not a call of this function."""
    assert isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
    args = fn.args
    positional = [a.arg for a in (*args.posonlyargs, *args.args)][offset:]
    if len(call.args) > len(positional) and not args.vararg:
        return False
    posonly = {a.arg for a in args.posonlyargs}
    names = {*(a for a in positional if a not in posonly), *(a.arg for a in args.kwonlyargs)}  # what a keyword may name
    keywords = [k.arg for k in call.keywords if k.arg]
    by_position = set(positional[: len(call.args)])
    # A keyword that names a parameter already given by position is given twice (a TypeError), unless the parameter is positional-only and
    # the function takes ``**kwargs``: Python then puts the keyword in kwargs, and the positional argument is the parameter's.
    if (by_position - posonly) & set(keywords) or len(set(keywords)) != len(keywords):
        return False
    if not args.kwarg and any(k not in names for k in keywords):
        return False
    given = by_position | {k for k in keywords if k in names}
    required = {a for a, d in zip(reversed(positional), [*reversed(args.defaults), *[None] * len(positional)], strict=False) if d is None}
    required |= {a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is None}
    return required <= given or any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords)


def _closed_call(call: ast.Call, scope: _Scope, seen: frozenset[Any], depth: int) -> bool:
    func = call.func
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
    if name in BOUNDED_CALLS:
        return True
    all_args = [*call.args, *(k.value for k in call.keywords)]
    if isinstance(func, ast.Attribute) and name in CONTAINER_METHODS:
        # ``TABLE.get(key)`` is a member of TABLE (or its default) whatever the key is, as ``TABLE[key]`` is; the other methods need closed arguments
        needed = call.args[1:] if name in ("get", "pop", "setdefault") else call.args
        return _closed(func.value, scope, seen, depth + 1) and all(_closed(a, scope, seen, depth + 1) for a in [*needed, *(k.value for k in call.keywords)])
    if isinstance(func, ast.Attribute) and name in STR_METHODS:
        return _closed(func.value, scope, seen, depth + 1) and all(_closed(a, scope, seen, depth + 1) for a in all_args)
    if isinstance(func, ast.Name) and name in PURE_CALLS:
        return all(_closed(a, scope, seen, depth + 1) for a in all_args)
    if isinstance(func, ast.Name) and name == "__iter_of__":
        return _closed(call.args[0], scope, seen, depth + 1)
    key = ("call", name)
    if key in seen or not name:
        return False
    defs = _defs_of(name)
    if not defs:
        return False
    if all(APP / "config" / "constants" in path.parents for _fn, path in defs):
        # a mapping helper from the constants package (``collection_to_label``): one output per input, so closed when its arguments are
        return all(_closed(a, scope, seen, depth + 1) for a in all_args)
    for fn, path in defs:
        for node in ast.walk(fn):
            if isinstance(node, ast.Return) and node.value is not None and not _closed(node.value, _Scope(_tree(path) or ast.Module(body=[], type_ignores=[]), fn), seen | {key}, depth + 1):
                return False
    return True


# ---- the statements ------------------------------------------------------------------------------------------------------------------


def _has_pragma(lines: list[str], lineno: int) -> bool:
    return any(0 <= i < len(lines) and PRAGMA.search(lines[i]) for i in (lineno - 1, lineno - 2))


def _cypherish(node: ast.AST) -> bool:
    text = "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}" for v in node.values) if isinstance(node, ast.JoinedStr) \
        else node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""
    return bool(CYPHERISH.search(text))


def _text_before(parts: list[ast.AST], i: int) -> str:
    prev = parts[i - 1] if i else None
    return prev.value if isinstance(prev, ast.Constant) and isinstance(prev.value, str) else ""


def _template(node: ast.AST, tree: ast.Module) -> bool:
    """Whether ``node`` is a query-looking string: a literal, or a module-level name bound to one (``QUERY.format(x)``, ``QUERY % x``, ``QUERY + x``)."""
    if _cypherish(node):
        return True
    if isinstance(node, ast.Name):
        bound = [n for n in tree.body if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == node.id for t in n.targets)]
        return len(bound) == 1 and _cypherish(bound[0].value) if bound else False
    return False


def _written_in(tree: ast.Module) -> Iterator[tuple[ast.expr, str, ast.AST | None]]:
    """(expression, the text just before it, its function) for everything written into a query-looking string."""
    for node, fn in _walk(tree):
        if isinstance(node, ast.JoinedStr) and _cypherish(node):
            for i, v in enumerate(node.values):
                if isinstance(v, ast.FormattedValue):
                    yield v.value, _text_before(node.values, i), fn
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format" and _template(node.func.value, tree):
            for a in [*node.args, *(k.value for k in node.keywords)]:
                yield a, "", fn
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod) and _template(node.left, tree):
            yield node.right, "", fn
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            for side, other in ((node.left, node.right), (node.right, node.left)):
                if (isinstance(side, (ast.Constant, ast.Name)) and _template(side, tree)) and not isinstance(other, ast.Constant) \
                        and not (isinstance(other, ast.Name) and _template(other, tree)):
                    yield other, side.value if isinstance(side, ast.Constant) and side is node.left else "", fn


def interpolations(path: Path) -> Iterator[tuple[int, str, str, str, ast.AST | None]]:
    """(line, function name, expression text, text before, function node) for each value written into a query-looking string."""
    for expr, before, fn in _written_in(ast.parse(path.read_text())):
        yield expr.lineno, (fn.name if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) else ""), ast.unparse(expr), before, fn


def _segment(lines: list[bytes], expr: ast.expr) -> str:
    """The expression as written in the file: stable across Python versions, unlike ``ast.unparse`` (columns are UTF-8 byte offsets)."""
    if expr.end_lineno is None or expr.end_col_offset is None:
        return " ".join(ast.unparse(expr).split())
    if expr.lineno == expr.end_lineno:
        text = lines[expr.lineno - 1][expr.col_offset : expr.end_col_offset]
    else:
        text = b"\n".join([lines[expr.lineno - 1][expr.col_offset :], *lines[expr.lineno : expr.end_lineno - 1], lines[expr.end_lineno - 1][: expr.end_col_offset]])
    return " ".join(text.decode("utf-8", "replace").split())


def listing() -> dict[str, dict[str, list[str]]]:
    return json.loads(LISTING.read_text())


@cache
def _unproven_in(files: tuple[str, ...], root: Path) -> list[tuple[str, ast.expr, str, str, str]]:
    """(file, expression, text before, function name, expression as written) for every written-in expression not provably closed."""
    found: list[tuple[str, ast.expr, str, str, str]] = []
    for name in files:
        path = root / name
        source = path.read_text()
        tree = ast.parse(source)
        lines = source.splitlines()
        raw = source.encode("utf-8").split(b"\n")
        for expr, before, fn in _written_in(tree):
            fn_name = fn.name if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) else ""
            if fn_name in OPEN_FOR_NQ or _has_pragma(lines, expr.lineno) or _closed(expr, _Scope(tree, fn), frozenset()):
                continue
            found.append((name, expr, before, fn_name, _segment(raw, expr)))
    return found


def reset() -> None:
    """Forget what was read and derived (a test that points ROOT and FILES at other files calls this before and after)."""
    for fn in (_search_paths, _calls_of, _defs_of, _enclosing, _class_body_statements, _owning_classes, _functions_by_place, _attribute_rebinds, _defining_bodies, _redefined_names,
               _module_level_walrus_names, _names_bound_at_the_top, _is_plain):  # the application's own files stay parsed
        fn.cache_clear()


def _unproven() -> list[tuple[str, ast.expr, str, str, str]]:
    return _unproven_in(tuple(FILES), ROOT)


def _bare_pragma(name: str, lineno: int) -> bool:
    lines = (ROOT / name).read_text().splitlines()
    return any(0 <= i < len(lines) and BARE_PRAGMA.search(lines[i]) for i in (lineno - 1, lineno - 2))


def violations() -> list[str]:
    """Every expression written into statement text that nothing proves closed and that no review has accepted.

    The review record (``query_vocabulary.json``, keyed by file, function and the expression as written) holds what the analysis cannot
    prove and a reviewer found closed by the way callers use it (a collection name checked by the schema validator, a label from a
    mapping). A value that is neither proved nor listed fails, whatever it is called."""
    known = listing()
    found: list[str] = []
    for name, expr, before, fn_name, written in _unproven():
        if written in known.get(name, {}).get(fn_name, []):
            continue
        where = f"{name}:{expr.lineno} ({fn_name}) {{{written}}}"
        if _bare_pragma(name, expr.lineno):
            why = "`# vocabulary: closed` needs a reason in parentheses, say why the text is a closed set: `# vocabulary: closed (<reason>)`"
        elif PAGING.search(before):
            why = "a value after SKIP/LIMIT/OFFSET: pass it as a parameter"
        elif PATH_BOUND.search(before):
            why = "a path length that is not a constant or clamp_hops(...)"
        else:
            why = ("its values are not provably a closed set: pass a value as a parameter. Text that is a closed choice comes from "
                   "constants, a conditional between them, a parameter every caller passes a constant for, or a helper that returns such text; "
                   "otherwise a reviewer lists it (python -m tests.support.query_vocabulary --regenerate) or marks it `# vocabulary: closed (<reason>)`")
        found.append(f"{where}: {why}")
    return found


def stale() -> list[tuple[str, str, str]]:
    """Listed entries that nothing needs any more (proved closed now, or gone): the list is a review record, not a pile."""
    needed = {(n, f, w) for n, _e, _b, f, w in _unproven()}
    return [(n, f, w) for n, fns in listing().items() for f, exprs in fns.items() for w in exprs if (n, f, w) not in needed]


def regenerate() -> None:
    out: dict[str, dict[str, list[str]]] = {}
    for name, _expr, before, fn_name, written in _unproven():
        if PAGING.search(before) or PATH_BOUND.search(before):
            continue  # these are never accepted by review: fix the code
        out.setdefault(name, {}).setdefault(fn_name, [])
        if written not in out[name][fn_name]:
            out[name][fn_name].append(written)
    LISTING.write_text(json.dumps({k: {f: sorted(v) for f, v in sorted(fs.items())} for k, fs in sorted(out.items())}, indent=1) + "\n")


if __name__ == "__main__":
    if "--regenerate" in sys.argv:
        regenerate()
    else:
        print("\n".join(violations()) or "ok")
