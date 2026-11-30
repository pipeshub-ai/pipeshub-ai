"""What goes into the text of a Cypher statement, found by walking the source (QA-N1a-26, QA-N1a-39).

The Neo4j parser keeps cache entries per distinct statement text for the life of the process, and no setting bounds them, so the
set of texts PipesHub can send has to be small and closed: values travel as parameters; only identifiers from closed sets and
path-length bounds (which Cypher cannot parameterise, and which are clamped) are written into the text.

``violations()`` checks every interpolation in every query-looking f-string of the graph store modules:
  quoted      a value inside quotes (``= '{x}'``) is a literal in the text: always a violation unless it is a constant
  path bound  a number in a path length (``*1..{n}``, ``{1,{n}}``) must be a constant or a name every assignment of which, in that
              function, is ``clamp_hops(...)`` or a constant
  paging      a value after SKIP, LIMIT or OFFSET
  anything else must be listed in ``query_vocabulary.json`` under its file and function (a fragment builder, a label, a
              parameter reference): a new interpolation fails until someone reviews it and adds it.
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
PAGING = re.compile(r"\b(SKIP|LIMIT|OFFSET)\s+$")
CONSTANT = re.compile(r"^(self\.|cls\.)?_*[A-Z][A-Z0-9_]*(\.[A-Z_][A-Z0-9_]*)*(\.value)?$|^(Collection|Neo4j)[A-Za-z]*\.[A-Z_]+(\.value)?$")
# Open, handed to the graph-hot-queries work (which rewrites that function): not listed, tracked by a strict xfail.
OPEN_FOR_NQ = {"get_records_by_status"}


def _walk(tree: ast.AST) -> Iterator[tuple[ast.AST, ast.AST | None]]:
    """(node, enclosing function node or None) for every node."""
    def go(node: ast.AST, fn: ast.AST | None) -> Iterator[tuple[ast.AST, ast.AST | None]]:
        for child in ast.iter_child_nodes(node):
            inner = child if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            yield child, inner
            yield from go(child, inner)
    yield from go(tree, None)


def _assignments(fn: ast.AST | None, name: str) -> list[ast.expr]:
    return [n.value for n in ast.walk(fn) if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)] if fn else []


def _is_clamped(fn: ast.AST | None, expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, int):
        return True
    if isinstance(expr, ast.BinOp):
        return _is_clamped(fn, expr.left) and _is_clamped(fn, expr.right)
    if isinstance(expr, ast.Call) and getattr(expr.func, "id", "") == "clamp_hops":
        return True
    if isinstance(expr, ast.Name):
        if CONSTANT.match(expr.id):
            return True
        found = _assignments(fn, expr.id)
        return bool(found) and all(_is_clamped(fn, v) for v in found)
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


def violations() -> list[str]:
    known = listing()
    found: list[str] = []
    for name in FILES:
        for line, fn_name, expr, before, _after, fn in interpolations(ROOT / name):
            if fn_name in OPEN_FOR_NQ:
                continue
            where = f"{name}:{line} ({fn_name}) {{{expr}}}"
            node = ast.parse(expr, mode="eval").body
            if PAGING.search(before) and not CONSTANT.match(expr):
                found.append(f"{where}: a value after SKIP/LIMIT/OFFSET: pass it as a parameter")
            elif PATH_BOUND.search(before) and not PAGING.search(before):
                if not _is_clamped(fn, node):
                    found.append(f"{where}: a path length that is not a constant or clamp_hops(...) in this function")
            elif QUOTED.search(before) and not CONSTANT.match(expr):
                found.append(f"{where}: a value inside quotes is a literal in the text: pass it as a parameter")
            elif CONSTANT.match(expr):
                continue
            elif expr not in known.get(name, {}).get(fn_name, []):
                found.append(f"{where}: not listed in tests/support/query_vocabulary.json (review it: a fragment or identifier from a closed set?)")
    return found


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
        print("\n".join(violations()) or "ok")
