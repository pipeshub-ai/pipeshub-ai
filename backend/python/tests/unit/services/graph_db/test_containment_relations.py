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

# Spelled pairs left in query text, per file. Each count must equal its ceiling: a query moved to the parameter
# lowers the number in the same change, so a stale ceiling never leaves room for a new pair. A new file starts at zero.
_SPELLED_PAIRS_CEILING = {
    "services/graph_db/arango/arango_http_provider.py": 34,
    "services/graph_db/arango/permission_scopes.py": 1,
    "services/graph_db/arango/permission_stamps.py": 2,
    "services/graph_db/interface/graph_db_provider.py": 3,
    "services/graph_db/neo4j/kh_scope.py": 6,
    "services/graph_db/neo4j/neo4j_provider.py": 61,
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


def test_each_file_spells_exactly_its_ceiling() -> None:
    found = _spelled_pairs()
    grown = {path: n for path, n in found.items() if n > _SPELLED_PAIRS_CEILING.get(path, 0)}
    assert not grown, f"spell the relations through containment.CONTAINMENT_RELATIONS instead: {grown}"
    stale = {path: (found.get(path, 0), ceiling) for path, ceiling in _SPELLED_PAIRS_CEILING.items()
             if found.get(path, 0) != ceiling}
    assert not stale, f"lower each ceiling to the count it now has (found, ceiling): {stale}"


def test_the_record_query_modules_spell_no_relation() -> None:
    for module in (record_query_rows, record_query_fragments):
        code = "\n".join(line for line in inspect.getsource(module).splitlines() if not line.lstrip().startswith("#"))
        assert not re.search(r"""["'][^"'\n]*(PARENT_CHILD|ATTACHMENT)[^"'\n]*["']""", code), module.__name__
    assert not hasattr(record_query_rows, "WALK_RELATION")


def _record_query_code(owner: type) -> dict[str, str]:
    """The source of every ``_record_query*`` member of ``owner`` and its bases, by name."""
    out = {}
    for klass in owner.__mro__:
        for name, member in vars(klass).items():
            if not name.startswith("_record_query") or name in out:
                continue
            function = getattr(member, "__func__", member)
            if callable(function):
                out[name] = inspect.getsource(function)
    return out


@pytest.mark.parametrize(("module", "owner", "builder", "walks"), [
    ("app.services.graph_db.neo4j.neo4j_provider", "Neo4jProvider", "_record_query_cypher",
     ("_WALK_LEVEL", "_walk_first_level")),
    ("app.services.graph_db.arango.arango_http_provider", "ArangoHTTPProvider", "_record_query_aql",
     ("_walk_query",)),
])
def test_each_store_record_query_binds_the_set(module: str, owner: str, builder: str, walks: tuple[str, ...]) -> None:
    import importlib

    klass = getattr(importlib.import_module(module), owner)
    code = _record_query_code(klass)
    assert {"_record_query_walk", builder} <= code.keys()
    for name in walks:
        value = inspect.getattr_static(klass, name)
        value = getattr(value, "__func__", value)
        code[name] = value if isinstance(value, str) else inspect.getsource(value)
    spelled = sorted(name for name, text in code.items() if _RELATION.search(text))
    assert not spelled, f"bind containment.containment_param() instead of spelling a relation: {spelled}"
    assert "containment" in code["_record_query_walk"] and "containment" in code[builder]


def test_the_navigator_reads_the_shared_set() -> None:
    from app.agents.actions.knowledge_graph import navigator

    # Its "Related" section lists every relation that is not containment, so a copy of the set could drift.
    assert navigator.CONTAINMENT_RELATIONS is CONTAINMENT_RELATIONS
    assert "_CONTAINMENT_RELATIONS" not in vars(navigator)
    assert set(navigator._CROSS_REF_RELATIONS) == {r.value for r in RecordRelations} - set(CONTAINMENT_RELATIONS)
