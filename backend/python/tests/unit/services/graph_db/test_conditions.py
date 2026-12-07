"""``Cond``: explicit operators, never an overloaded ``None``."""

import pytest

from app.services.graph_db.conditions import Cond, EdgeSpec, check_conditions, holds

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(("cond", "doc", "expected"), [
    (Cond("v", "eq", 3), {"v": 3}, True),
    (Cond("v", "eq", 3), {"v": 4}, False),
    (Cond("v", "eq", 3), {}, False),
    (Cond("v", "eq", 3), {"v": None}, False),
    (Cond("v", "is_null"), {}, True),
    (Cond("v", "is_null"), {"v": None}, True),
    (Cond("v", "is_null"), {"v": 0}, False),
    (Cond("v", "null_or_eq", 3), {}, True),
    (Cond("v", "null_or_eq", 3), {"v": 3}, True),
    (Cond("v", "null_or_eq", 3), {"v": 4}, False),
    (Cond("v", "null_or_le", 5), {}, True),
    (Cond("v", "null_or_le", 5), {"v": 5}, True),
    (Cond("v", "null_or_le", 5), {"v": 4}, True),
    (Cond("v", "null_or_le", 5), {"v": 6}, False),
    (Cond("v", "null_or_le", 5), {"v": 0}, True),
    (Cond("v", "null_or_le", 5), {"v": "a"}, False),
    (Cond("v", "null_or_le", 5), {"v": True}, False),
    (Cond("v", "not_true"), {}, True),
    (Cond("v", "not_true"), {"v": None}, True),
    (Cond("v", "not_true"), {"v": False}, True),
    (Cond("v", "not_true"), {"v": "x"}, True),
    (Cond("v", "not_true"), {"v": 1}, True),
    (Cond("v", "not_true"), {"v": True}, False),
    (Cond("v", "not_false"), {}, True),
    (Cond("v", "not_false"), {"v": True}, True),
    (Cond("v", "not_false"), {"v": 0}, True),
    (Cond("v", "not_false"), {"v": False}, False),
    (Cond("v", "is_true"), {"v": True}, True),
    (Cond("v", "is_true"), {"v": 1}, False),
    (Cond("v", "is_true"), {"v": "true"}, False),
    (Cond("v", "is_true"), {}, False),
    (Cond("v", "not_null"), {"v": False}, True),
    (Cond("v", "not_null"), {"v": None}, False),
    (Cond("v", "not_null"), {}, False),
    (Cond("v", "ge", 5), {"v": 5}, True),
    (Cond("v", "ge", 5), {"v": 6.5}, True),
    (Cond("v", "ge", 5), {"v": 4}, False),
    (Cond("v", "ge", 5), {}, False),
    (Cond("v", "ge", 0), {"v": True}, False),
    (Cond("v", "ge", 0), {"v": "9"}, False),
    (Cond("v", "contains_text", "Port"), {"v": "q3 report.pdf"}, True),
    (Cond("v", "contains_text", "q3 report.pdf"), {"v": "Q3 Report.PDF"}, True),
    (Cond("v", "contains_text", "port"), {"v": "q3 summary"}, False),
    (Cond("v", "contains_text", "5"), {"v": 5}, False),
    (Cond("v", "contains_text", "x"), {}, False),
    (Cond("v", "contains_text", "x"), {"v": None}, False),
    (Cond("v", "contains_text", "%"), {"v": "abc"}, False),
    # A word-final Σ lowercases to ς in some stores and σ in others: both read as σ.
    (Cond("v", "contains_text", "Σ"), {"v": "ΟΣ"}, True),
    (Cond("v", "contains_text", "σ"), {"v": "ος"}, True),
    (Cond("v", "contains_text", "ς"), {"v": "ΣΟ"}, True),
    # İ lowercases to "i" plus a combining dot in some stores and to "i" in others: both read as "i".
    (Cond("v", "contains_text", "in"), {"v": "İN"}, True),
    (Cond("v", "contains_text", "İn"), {"v": "in"}, True),
])
def test_holds(cond: Cond, doc: dict, expected: bool) -> None:
    assert holds(cond, doc) is expected


@pytest.mark.parametrize("make", [
    lambda: Cond("v", "eq", None),
    lambda: Cond("v", "null_or_le", None),
    lambda: Cond("v", "null_or_eq", None),
    lambda: Cond("v", "eq", True),
    lambda: Cond("v", "is_null", 1),
    lambda: Cond("v", "not_true", True),
    lambda: Cond("v", "not_true", False),
    lambda: Cond("v", "gt", 1),
    lambda: Cond("", "eq", 1),
    lambda: Cond("v", "null_or_le", "x"),
    lambda: Cond("v", "ge", "x"),
    lambda: Cond("v", "ge", None),
    lambda: Cond("v", "is_true", True),
    lambda: Cond("v", "not_null", 1),
    lambda: Cond("v", "not_false", False),
    lambda: Cond("v", "contains_text", ""),
    lambda: Cond("v", "contains_text", 5),
    lambda: Cond("v", "contains_text", None),
])
def test_a_condition_cannot_be_ambiguous(make) -> None:
    with pytest.raises(ValueError):
        make()


def test_a_write_needs_a_condition() -> None:
    with pytest.raises(ValueError):
        check_conditions([])


def test_an_edge_spec_matches_by_collection_direction_other_end_and_type() -> None:
    parents = EdgeSpec("nodeRelations", "out", "records", ("PARENT_CHILD",))
    assert parents.matches("nodeRelations", "out", "records", "PARENT_CHILD")
    assert not parents.matches("nodeRelations", "in", "records", "PARENT_CHILD")
    assert not parents.matches("nodeRelations", "out", "files", "PARENT_CHILD")
    assert not parents.matches("nodeRelations", "out", "records", "ATTACHMENT")
    assert not parents.matches("permission", "out", "records", "PARENT_CHILD")
    assert EdgeSpec().matches("permission", "in", "users", None)


@pytest.mark.parametrize("make", [
    lambda: EdgeSpec(direction="up"),
    lambda: EdgeSpec(relationship_types=("PARENT_CHILD",)),
    lambda: EdgeSpec("nodeRelations", relationship_types=["x"]),
])
def test_an_edge_spec_says_one_thing(make) -> None:
    with pytest.raises(ValueError):
        make()


def test_pg_condition_case_is_one_text() -> None:
    """The PostgreSQL statements spell the conditions and the edge match literally (a statement is never formatted): the
    copies must stay the same text."""
    import re
    from pathlib import Path

    from app.services.graph_db.postgres import core

    src = Path(core.__file__).read_text(encoding="utf-8")
    cases = re.findall(r"WHERE NOT CASE(.*?)ELSE false END", src, re.S)
    assert len(cases) == 5
    assert len({" ".join(c.split()) for c in cases}) == 1
    edges = re.findall(r"CROSS JOIN LATERAL \((.*?)AND \(i\.r IS NULL OR x\.rt = ANY\(i\.r\)\)", src, re.S)
    assert len(edges) == 2

    def norm(text: str) -> str:
        return re.sub(r"= (k|n\.id) ", "= KEY ", re.sub(r"\$\d+", "$", " ".join(text.split())))
    assert len({norm(e) for e in edges}) == 1


def test_neo4j_contains_text_never_reads_a_json_encoded_field_as_text() -> None:
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    clauses, _ = Neo4jProvider._condition_clauses([Cond("resultSchema", "contains_text", "type")], collection="artifacts")
    assert clauses == ["false"]
    # The same field name in a collection that stores it plainly is text.
    clauses, _ = Neo4jProvider._condition_clauses([Cond("resultSchema", "contains_text", "type")], collection="records")
    assert "CONTAINS" in clauses[0]


def test_a_condition_on_key_reads_the_stored_id() -> None:
    import json

    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.services.graph_db.postgres.core import _conds

    clauses, _ = Neo4jProvider._condition_clauses([Cond("_key", "eq", "k1"), Cond("name", "eq", "x")])
    assert clauses == ["n.`id` = $v0", "n.`name` = $v1"]
    assert [c["f"] for c in json.loads(_conds([Cond("_key", "contains_text", "k"), Cond("name", "eq", "x")]))] == ["id", "name"]


def test_an_arango_condition_on_id_reads_the_stored_key() -> None:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    _, binds = ArangoHTTPProvider._condition_filters([Cond("id", "eq", "k1"), Cond("name", "eq", "x")])
    assert (binds["f0"], binds["f1"]) == ("_key", "name")
