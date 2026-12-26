"""The candidate scan of both providers prunes known state category and list-field
misses only: a record with no stored state category or list, or no type node, stays
a candidate for the evaluator, and a negated condition prunes nothing."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import Pushdown, PushedList, pushdown
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _neo4j(pushed: Pushdown) -> tuple[str, dict]:
    built = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())._record_query_cypher(pushed)
    assert built is not None
    return built


def _arango(pushed: Pushdown) -> tuple[str, dict]:
    built = ArangoHTTPProvider(MagicMock(), MagicMock())._record_query_aql(pushed)
    assert built is not None
    return built


def test_a_state_category_in_drops_only_a_stored_category_outside_it() -> None:
    pushed = pushdown(RecordQuery.model_validate({"where": [{"field": "state_category", "in": ["done"]}]}))
    cypher, params = _neo4j(pushed)
    assert "w.stateCategory IS NOT NULL AND NOT w.stateCategory IN $state_categories_0" in cypher
    assert "NOT EXISTS { MATCH (rec)-[:IS_OF_TYPE]->(w) WHERE (w:Ticket OR w:Project OR w:Prs)" in cypher
    assert params["state_categories_0"] == ["done"]
    aql, bind = _arango(pushed)
    assert "w.stateCategory != null AND w.stateCategory NOT IN @state_categories_0" in aql and "== 0" in aql
    assert 'IS_SAME_COLLECTION("prs", w)' in aql
    assert bind["state_categories_0"] == ["done"]


def test_a_list_in_drops_only_a_stored_list_with_none_of_the_values() -> None:
    pushed = pushdown(RecordQuery.model_validate({"where": [{"field": "release", "in": ["2.0"]}]}))
    cypher, params = _neo4j(pushed)
    assert "t.fixVersions IS NOT NULL AND none(v IN t.fixVersions WHERE " in cypher
    assert "toUpper(trim(toString(v))) IN $lists_0)" in cypher
    assert params["lists_0"] == ["2.0"]
    aql, bind = _arango(pushed)
    assert "IS_ARRAY(t.fixVersions)" in aql and "IN @lists_0]) == 0" in aql and bind["lists_0"] == ["2.0"]


def test_a_negated_state_category_adds_no_clause() -> None:
    pushed = pushdown(RecordQuery.model_validate({"where": [{"not": {"field": "state_category", "in": ["done"]}}]}))
    assert "stateCategory" not in _neo4j(pushed)[0] and "stateCategory" not in _arango(pushed)[0]


@pytest.mark.parametrize("build", [_neo4j, _arango])
def test_a_list_property_outside_the_registry_is_refused(build: object) -> None:
    with pytest.raises(ValueError, match="not a list property"):
        build(Pushdown(lists=[PushedList(property="x}) DETACH DELETE rec //", values=["A"])]))  # type: ignore[operator]
