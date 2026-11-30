"""What goes into the text of a Cypher statement, found by walking the source.

The Neo4j parser keeps cache entries per distinct statement text for the life of the process, and no setting bounds them, so the
set of texts PipesHub can send has to be small and closed: values travel as parameters; only identifiers from closed sets and
path-length bounds (which Cypher cannot parameterise, and which are clamped) are written into the text.

``violations()`` checks every interpolation in every query-looking f-string of the graph store modules. These are the ones that
open the set, and they fail the build:
  quoted      a value inside quotes (``= '{x}'``) is a literal in the text: always a violation unless it is a constant
  path bound  a number in a path length (``*1..{n}``, ``{1,{n}}``) must be a constant or a name every assignment of which, in that
              function, is ``clamp_hops(...)`` or a constant
  paging      a value after SKIP, LIMIT or OFFSET
  value-like  an expression that names a value (an id, an email, a limit, a count...) is not a fragment: pass it as a parameter,
              unless it is listed in ``query_vocabulary.json`` after review
Every other interpolation (a label, an index hint, a fragment a ``_cypher_*`` helper builds) is a fragment from a closed set. It does
not fail the build: ``unreviewed()`` lists the ones not yet in ``query_vocabulary.json`` and the test reports them as a warning. What
bounds the set in the end is measured, not reviewed: the dynamic test sends the same call with other values and compares the
texts, and the nightly replays the texts product code really sends and holds the heap to what they cost. A fragment list that fails
every pull request which adds a label, in whichever order the pull requests land, only moves that review to the wrong time.
``python -m tests.support.query_vocabulary --regenerate`` rewrites the list from the current source (review the diff).
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).resolve().parents[2] / "app" / "services" / "graph_db"
LISTING = Path(__file__).with_name("query_vocabulary.json")
FILES = [
    "neo4j/neo4j_provider.py", "neo4j/kh_scope.py", "neo4j/permission_scopes.py", "neo4j/permission_stamps.py",
    "entity_index_queries.py", "vector_membership_queries.py", "../../modules/named_entities/graph_ops.py",
]
CYPHERISH = re.compile(r"\b(MATCH|RETURN|MERGE|UNWIND|CREATE|DELETE|WHERE|SET|ORDER BY|AND|CALL|OPTIONAL|SKIP|LIMIT|OFFSET)\b")
QUOTED = re.compile(r"['\"]$")
PATH_BOUND = re.compile(r"(\*\d*\.\.|\{\d*,|\.\.)$")
# Names that say "this is data": a statement text containing one per request is a new text per request.
VALUE_NAME = re.compile(r"(^|_)(id|ids|email|emails|name|names|value|values|limit|offset|skip|size|count|page|batch|depth|hops|ts|timestamp|key|keys|user|org|query|text|term)($|_)", re.I)
PAGING = re.compile(r"\b(SKIP|LIMIT|OFFSET)\s+$")
CONSTANT = re.compile(r"^(self\.|cls\.)?_*[A-Z][A-Z0-9_]*(\.[A-Z_][A-Z0-9_]*)*(\.value)?$|^(Collection|Neo4j)[A-Za-z]*\.[A-Z_]+(\.value)?$")
# Open: that function is being rewritten elsewhere; not listed, tracked by a strict xfail.
OPEN_FOR_NQ = {"get_records_by_status"}


def _walk(tree: ast.AST) -> Iterator[tuple[ast.AST, ast.AST | None]]:
    """(node, enclosing function node or None) for every node."""
    def go(node: ast.AST, fn: ast.AST | None) -> Iterator[tuple[ast.AST, ast.AST | None]]:
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            yield child, inner
            yield from go(child, inner)
    yield from go(tree, None)


_UNBOUNDED = ast.parse("unbounded()", mode="eval").body  # stands for a write whose result nothing proves bounded


def _assignments(fn: ast.AST | None, name: str) -> list[ast.expr]:
    """Every write to ``name`` in ``fn``: plain and annotated assignments (their value), and an augmented assignment (``name += x``),
    whose result is not bounded by anything the checker can see."""
    if fn is None:
        return []
    found: list[ast.expr] = []
    for n in ast.walk(fn):
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in n.targets):
            found.append(n.value)
        elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == name and n.value is not None:
            found.append(n.value)
        elif isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name) and n.target.id == name:
            found.append(_UNBOUNDED)
    return found


def _is_clamped(fn: ast.AST | None, expr: ast.expr, _seen: frozenset[str] = frozenset()) -> bool:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, int):
        return True
    if isinstance(expr, ast.BinOp):
        return _is_clamped(fn, expr.left, _seen) and _is_clamped(fn, expr.right, _seen)
    if isinstance(expr, ast.Call) and getattr(expr.func, "id", "") == "clamp_hops":
        return True
    if isinstance(expr, ast.Name):
        if CONSTANT.match(expr.id):
            return True
        if expr.id in _seen:  # ``depth = depth + x``: a name defined by itself is not bounded by that
            return False
        found = _assignments(fn, expr.id)
        return bool(found) and all(_is_clamped(fn, v, _seen | {expr.id}) for v in found)
    return CONSTANT.match(ast.unparse(expr)) is not None


def interpolations(path: Path) -> Iterator[tuple[int, str, str, str, str, ast.AST | None]]:
    """(line, function name, expression, text before, text after, function node) for each value in a query-looking f-string."""
    for node, fn in _walk(ast.parse(path.read_text())):
        if not isinstance(node, ast.JoinedStr):
            continue
        text = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
        if not CYPHERISH.search(text):
            continue
        for i, v in enumerate(node.values):
            if isinstance(v, ast.FormattedValue):
                before = node.values[i - 1].value if i and isinstance(node.values[i - 1], ast.Constant) else ""
                after = node.values[i + 1].value if i + 1 < len(node.values) and isinstance(node.values[i + 1], ast.Constant) else ""
                yield v.lineno, (fn.name if fn else ""), ast.unparse(v.value), before, after, fn


def listing() -> dict[str, dict[str, list[str]]]:
    return json.loads(LISTING.read_text())


def _value_like(expr: str) -> bool:
    """Whether the expression names a value: a variable or call argument, not an attribute of a constant (``X.value``) and not the
    condition that chooses between two fragments (``' AND x' if flag else ''`` is one of two texts whatever ``flag`` is)."""
    def names(node: ast.AST) -> Iterator[str]:
        if isinstance(node, ast.Name):
            yield node.id
        elif isinstance(node, ast.Attribute):
            yield node.attr  # ``filters.user_id`` names a value by its attribute
        for field, child in ast.iter_fields(node):
            if isinstance(node, ast.IfExp) and field == "test":
                continue
            for item in child if isinstance(child, list) else [child]:
                if isinstance(item, ast.AST):
                    yield from names(item)

    return any(VALUE_NAME.search(n) for n in names(ast.parse(expr, mode="eval").body))


def _findings(*, hard: bool) -> list[str]:
    known = listing()
    found: list[str] = []
    for name in FILES:
        for line, fn_name, expr, before, _after, fn in interpolations(ROOT / name):
            if fn_name in OPEN_FOR_NQ:
                continue
            where = f"{name}:{line} ({fn_name}) {{{expr}}}"
            node = ast.parse(expr, mode="eval").body
            listed = expr in known.get(name, {}).get(fn_name, [])
            if PAGING.search(before) and not CONSTANT.match(expr):
                kind, why = "hard", "a value after SKIP/LIMIT/OFFSET: pass it as a parameter"
            elif PATH_BOUND.search(before) and not PAGING.search(before):
                if _is_clamped(fn, node):
                    continue
                kind, why = "hard", "a path length that is not a constant or clamp_hops(...) in this function"
            elif QUOTED.search(before) and not CONSTANT.match(expr):
                kind, why = "hard", "a value inside quotes is a literal in the text: pass it as a parameter"
            elif CONSTANT.match(expr) or listed:
                continue
            elif _value_like(expr):
                kind, why = "hard", "names a value (an id, a limit, a count...): pass it as a parameter, or review it and list it in tests/support/query_vocabulary.json"
            else:
                kind, why = "soft", "a fragment or identifier not listed in tests/support/query_vocabulary.json (a closed set? then list it with --regenerate)"
            if (kind == "hard") == hard:
                found.append(f"{where}: {why}")
    return found


def violations() -> list[str]:
    """The interpolations that open the set of statement texts."""
    return _findings(hard=True)


def unreviewed() -> list[str]:
    """Fragments that are not in the listing yet (reported, not failed)."""
    return _findings(hard=False)


def regenerate() -> None:
    out: dict[str, dict[str, list[str]]] = {}
    for name in FILES:
        for _line, fn_name, expr, before, _after, _fn in interpolations(ROOT / name):
            if fn_name in OPEN_FOR_NQ or PAGING.search(before) or PATH_BOUND.search(before) or CONSTANT.match(expr) or before.endswith(("'", '"')):
                continue
            out.setdefault(name, {}).setdefault(fn_name, [])
            if expr not in out[name][fn_name]:
                out[name][fn_name].append(expr)
    LISTING.write_text(json.dumps({k: {f: sorted(v) for f, v in sorted(fs.items())} for k, fs in sorted(out.items())}, indent=1) + "\n")


if __name__ == "__main__":
    if "--regenerate" in sys.argv:
        regenerate()
    else:
        print("\n".join(violations() + ["(unreviewed) " + u for u in unreviewed()]) or "ok")
