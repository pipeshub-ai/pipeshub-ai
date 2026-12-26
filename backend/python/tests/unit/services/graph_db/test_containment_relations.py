"""Containment is one relation set, passed to the store as a parameter.

A walk or parent read that spells its own copy of the relations drifts from the others: the record query's
walk once followed PARENT_CHILD alone, so ``inside`` on a page missed its attachments while every other
containment reader followed both. These tests keep the record query's readers on the shared constant and stop
the number of spelled pairs in the graph and retrieval code from growing.
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

from app.config.constants.arangodb import RecordRelations
from app.services.graph_db.common import record_query_fragments, record_query_rows
from app.services.graph_db.common.containment import (
    CONTAINMENT_RELATIONS,
    containment_param,
)

_APP = Path(__file__).resolve().parents[4] / "app"
_SCANNED = (_APP / "services" / "graph_db", _APP / "modules" / "retrieval")
_PAIR = re.compile(r"""["']PARENT_CHILD["']\s*,\s*["']ATTACHMENT["']|["']ATTACHMENT["']\s*,\s*["']PARENT_CHILD["']""")
_RELATION = re.compile(r"PARENT_CHILD|ATTACHMENT")

# Spelled pairs left in query text, per file, when the shared constant was added. A file may only go down;
# a new file starts at zero. Lower a number when a query moves to the parameter.
_SPELLED_PAIRS_CEILING = {
    "services/graph_db/arango/arango_http_provider.py": 35,
    "services/graph_db/arango/permission_scopes.py": 1,
    "services/graph_db/arango/permission_stamps.py": 2,
    "services/graph_db/interface/graph_db_provider.py": 3,
    "services/graph_db/neo4j/kh_scope.py": 6,
    "services/graph_db/neo4j/neo4j_provider.py": 62,
    "services/graph_db/neo4j/permission_scopes.py": 1,
    "services/graph_db/neo4j/permission_stamps.py": 1,
    "services/graph_db/postgres/hierarchy.py": 13,
    "services/graph_db/postgres/kb.py": 1,
    "services/graph_db/postgres/kg/hierarchy.py": 1,
    "services/graph_db/postgres/kg/model.py": 1,
    "services/graph_db/postgres/kg/trash.py": 1,
    "services/graph_db/postgres/lookups.py": 11,
    "services/graph_db/postgres/permission_stamps.py": 2,
    "services/graph_db/postgres/permissions.py": 1,
    "services/graph_db/postgres/trash.py": 8,
}


def _spelled_pairs() -> dict[str, int]:
    found = {}
    for root in _SCANNED:
        for path in sorted(root.rglob("*.py")):
            n = len(_PAIR.findall(path.read_text(encoding="utf-8")))
            if n:
                found[path.relative_to(_APP).as_posix()] = n
    return found


def test_the_set_is_a_childs_parent_and_an_attachments_carrier() -> None:
    assert CONTAINMENT_RELATIONS == (RecordRelations.PARENT_CHILD.value, RecordRelations.ATTACHMENT.value)
    assert containment_param() == ["PARENT_CHILD", "ATTACHMENT"]
    assert containment_param(("ATTACHMENT",)) == ["ATTACHMENT"]


@pytest.mark.parametrize("relation", ["LINKED_TO", "BLOCKS", "", "PARENT_CHILD' OR true"])
def test_a_relation_outside_the_set_never_reaches_a_query(relation: str) -> None:
    with pytest.raises(ValueError, match="not a containment relation"):
        containment_param(("PARENT_CHILD", relation))


def test_no_file_spells_more_pairs_than_it_did() -> None:
    grown = {path: n for path, n in _spelled_pairs().items() if n > _SPELLED_PAIRS_CEILING.get(path, 0)}
    assert not grown, f"spell the relations through containment.CONTAINMENT_RELATIONS instead: {grown}"


def test_the_record_query_modules_spell_no_relation() -> None:
    for module in (record_query_rows, record_query_fragments):
        code = "\n".join(line for line in inspect.getsource(module).splitlines() if not line.lstrip().startswith("#"))
        assert not re.search(r"""["'][^"'\n]*(PARENT_CHILD|ATTACHMENT)[^"'\n]*["']""", code), module.__name__
    assert not hasattr(record_query_rows, "WALK_RELATION")


@pytest.mark.parametrize(("module", "names"), [
    ("app.services.graph_db.neo4j.neo4j_provider", ("Neo4jProvider._WALK_LEVEL", "Neo4jProvider._walk_first_level",
                                                     "Neo4jProvider._record_query_walk")),
    ("app.services.graph_db.arango.arango_http_provider", ("ArangoHTTPProvider._walk_query",
                                                            "ArangoHTTPProvider._record_query_walk")),
])
def test_each_store_walk_binds_the_set(module: str, names: tuple[str, ...]) -> None:
    import importlib

    mod = importlib.import_module(module)
    texts = []
    for name in names:
        owner, attr = name.split(".")
        value = inspect.getattr_static(getattr(mod, owner), attr)
        value = getattr(value, "__func__", value)
        texts.append(value if isinstance(value, str) else inspect.getsource(value))
    joined = "\n".join(texts)
    assert not _RELATION.search(joined), "a walk spells a relation instead of binding the containment set"
    assert "containment" in joined
