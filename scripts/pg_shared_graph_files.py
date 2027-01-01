"""Prints the shared graph test files (tests/integration/graph_db/test_*.py) that have a PostgreSQL case, one path a line.

A file has one when a pytest fixture's params or a parametrize call's values list the string "postgres". backend-matrix.yml runs
these files' Neo4j and ArangoDB cases (-k neo4j, -k arango) and never their PostgreSQL ones; pg-runtime.yml runs those with
-k 'postgres and not neo4j and not arango', for the files this prints, so a PostgreSQL case added to a shared file runs
without a workflow change. The files in ELSEWHERE run their PostgreSQL cases in another step of pg-runtime.yml; with --local those
that only have a shard of their own are printed too, for scripts/pg_graph_it_local.sh, which has no shards.
Run from backend/python (scripts/pg_graph_it_local.sh and pg-runtime.yml do).
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

SUITE = Path("tests/integration/graph_db")
# the source-account step, with PERM_SOURCE_ACCOUNTS=1, as permission-conformance.yml runs its Neo4j and ArangoDB cases
OWN_SETUP = {"test_licence_gate_write_real_backends.py"}
# the record query's step, with the tiles it answers: more cases than the shard of the other shared files has room for
OWN_SHARD = {
    "test_record_query_real_backends.py",
    "test_record_query_attributes_real_backends.py",
    "test_record_query_queryable_real_backends.py",
    "test_find_records_tracker_real_backends.py",
    "test_dashboard_tiles_real_backends.py",
}
ELSEWHERE = OWN_SETUP | OWN_SHARD
# The custom source suites have a step of their own in pg-runtime.yml, which runs every file of this name.
OWN_STEP = "test_custom_source_"


def _names_postgres(node: ast.AST) -> bool:
    return isinstance(node, (ast.List, ast.Tuple)) and any(
        isinstance(e, ast.Constant) and e.value == "postgres" for e in node.elts
    )


def _postgres_fixtures(tree: ast.AST) -> set[str]:
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for d in node.decorator_list
        if isinstance(d, ast.Call) and (d.func.attr if isinstance(d.func, ast.Attribute) else getattr(d.func, "id", "")) == "fixture"
        and any(k.arg == "params" and _names_postgres(k.value) for k in d.keywords)
    }


def _imports_postgres_fixture(tree: ast.AST, suite: Path) -> bool:
    """Whether the file takes a backend-parametrised fixture from another file of the suite, whose PostgreSQL case then
    runs under this file's name too."""
    package = ".".join(SUITE.parts)
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not (node.module or "").startswith(package + "."):
            continue
        sibling = suite / (node.module.removeprefix(package + ".").replace(".", "/") + ".py")
        if sibling.is_file() and {a.name for a in node.names} & _postgres_fixtures(ast.parse(sibling.read_text(encoding="utf-8"))):
            return True
    return False


def has_postgres_case(source: str, suite: Path = SUITE) -> bool:
    tree = ast.parse(source)
    if _imports_postgres_fixture(tree, suite):
        return True
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if name == "fixture" and any(k.arg == "params" and _names_postgres(k.value) for k in node.keywords):
            return True
        if name == "parametrize" and len(node.args) >= 2 and _names_postgres(node.args[1]):
            return True
    return False


def shared_files(suite: Path = SUITE, *, leave_out: set[str] = ELSEWHERE) -> list[str]:
    return [
        str(path)
        for path in sorted(suite.glob("test_*.py"))
        if path.name not in leave_out and not path.name.startswith(OWN_STEP) and has_postgres_case(path.read_text(encoding="utf-8"))
    ]


if __name__ == "__main__":
    found = shared_files(leave_out=OWN_SETUP if "--local" in sys.argv[1:] else ELSEWHERE)
    if not found:
        sys.exit(f"pg_shared_graph_files: no shared graph test file under {SUITE} has a PostgreSQL case (run from backend/python)")
    sys.stdout.write("\n".join(found) + "\n")
