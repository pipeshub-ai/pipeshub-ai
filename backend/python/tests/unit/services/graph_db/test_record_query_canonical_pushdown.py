"""The candidate scan never drops a record the evaluator would count: pushdown sends the evaluator's canonical keyword
(NFC, trimmed, upper case) of each asked value, and both providers compare a stored list value trimmed and upper
case, keeping every record with a stored value outside printable ASCII, whose canonical form a store cannot compute
(NFC, Unicode case mapping)."""

from __future__ import annotations

import re
from unittest.mock import MagicMock

import pytest

from app.modules.retrieval.record_query.evaluate import Verdict, _field
from app.modules.retrieval.record_query.model import FieldCondition, RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _query(field: str, values: list[str]) -> RecordQuery:
    return RecordQuery.model_validate({"where": [{"field": field, "in": values}]})


def test_asked_values_go_down_in_the_evaluators_canonical_form() -> None:
    pushed = pushdown(RecordQuery.model_validate({"where": [
        {"field": "source", "in": [" jira "]},
        {"field": "record_type", "in": ["ticket\t"]},
        {"field": "labels", "in": [" checkout", "cafe\u0301", "   "]},
    ]}))
    assert pushed["sources"] == ["JIRA"]
    assert pushed["record_types"] == ["TICKET"]
    assert pushed["lists"][0]["values"] == ["CAF\u00c9", "CHECKOUT"]


def test_both_providers_trim_and_keep_what_they_cannot_judge() -> None:
    pushed = pushdown(_query("labels", ["checkout"]))
    cypher, params = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())._record_query_cypher(pushed)
    assert "none(v IN t.labels WHERE NOT toString(v) =~ '[ -~]*' OR toUpper(trim(toString(v))) IN $lists_0)" in cypher
    assert params["lists_0"] == ["CHECKOUT"]
    aql, bind = ArangoHTTPProvider(MagicMock(), MagicMock())._record_query_aql(pushed)
    assert 't.labels[* FILTER NOT REGEX_TEST(TO_STRING(CURRENT), "^[ -~]*$")' in aql
    assert "OR UPPER(TRIM(TO_STRING(CURRENT))) IN @lists_0]) == 0" in aql
    assert bind["lists_0"] == ["CHECKOUT"]


def _store_keeps(stored: list[str], wanted: list[str]) -> bool:
    """The providers' list clause, in Python: a stored value matches trimmed and upper case, or is not plain."""
    return any(not re.fullmatch(r"[ -~]*", s) or s.strip(" ").upper() in wanted for s in stored)


@pytest.mark.parametrize(("stored", "asked"), [
    (["Checkout "], "checkout"),
    (["cafe\u0301"], "caf\u00e9"),
    (["caf\u00e9"], "cafe\u0301"),
    (["\u212a"], "k"),  # Kelvin sign: lower case is k, upper case is itself
    (["stra\u00dfe"], "STRASSE"),
    (["ONE", "  two  "], " Two"),
    (["x"], "y"),
])
def test_the_scan_keeps_every_record_the_evaluator_counts(stored: list[str], asked: str) -> None:
    pushed = pushdown(_query("labels", [asked]))["lists"][0]["values"]
    condition = FieldCondition.model_validate({"field": "labels", "in": [asked]})
    verdict: Verdict = _field(condition, {"ticket": {"labels": stored}})
    if verdict.value:
        assert _store_keeps(stored, pushed)
