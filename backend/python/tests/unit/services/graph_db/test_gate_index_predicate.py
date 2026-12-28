"""graph_0033's index of the edges to apps by grantee carries ``from_id >= ''`` in its predicate, so the planner uses it only for a statement that states
that condition (or bounds the holder by given ids). The gate and the read of a user's role on apps state it, each for one holder at a time: under graph_0032, reads of an app's edges by to_id planned
on the gate's index and walked every edge to apps of their kind in the organisation."""
from __future__ import annotations

import ast
import re
from pathlib import Path

APP = Path(__file__).resolve().parents[4] / "app"
REVISION = Path(__file__).resolve().parents[5] / "db" / "versions" / "graph" / "0033_edges_app_by_grantee.py"
MARK = re.compile(r"from_id\s*>=\s*''")


def _online_indexes() -> list[dict]:
    """The revision's ``ONLINE_INDEXES``, read without importing it (it imports alembic, which the services' unit environment does not install)."""
    for node in ast.parse(REVISION.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "ONLINE_INDEXES" for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("no ONLINE_INDEXES in the revision")


def test_the_index_predicate_holds_the_mark() -> None:
    (ix,) = _online_indexes()
    assert ix["name"] == "edges_app_by_grantee" and MARK.search(ix["where"]) and "to_coll = 'apps'" in ix["where"], ix


def test_only_the_statements_that_seek_by_holder_state_it() -> None:
    from app.services.graph_db.postgres import permissions

    found = {p.relative_to(APP).as_posix(): len(MARK.findall(p.read_text(encoding="utf-8"))) for p in APP.rglob("*.py") if MARK.search(p.read_text(encoding="utf-8"))}
    assert found == {"services/graph_db/postgres/permissions.py": found.get("services/graph_db/postgres/permissions.py", 0)} and len(MARK.findall(permissions._GATE_SQL)) == 1, found
