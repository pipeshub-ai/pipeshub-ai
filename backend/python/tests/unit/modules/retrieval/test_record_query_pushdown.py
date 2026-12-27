"""What a record query pushes down: container conditions stay apart, and ``facts`` names every edge the evaluator
decides a condition or a group on, nested ones included, so hydration never caps one away. The stores apply both in
tests/integration/graph_db/test_record_query_real_backends.py."""
from __future__ import annotations

from typing import Any

from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.common.record_query_rows import matches_nothing


def _q(**kw: Any) -> RecordQuery:  # noqa: ANN401
    return RecordQuery.model_validate(kw)


def test_two_container_conditions_are_kept_apart_not_intersected() -> None:
    # A record in "child" (under "root") meets both; intersecting the ids would have said no record can.
    pushed = pushdown(_q(where=[{"field": "container", "in": ["root"]}, {"field": "container", "in": ["child", "jira"]}]))
    assert pushed["containers"] == [["root"], ["child", "jira"]]
    assert not matches_nothing(pushed)


def test_an_empty_container_clause_matches_nothing() -> None:
    assert matches_nothing({"containers": [["a"], []]})


def test_facts_name_every_decided_edge_nested_ones_included() -> None:
    pushed = pushdown(_q(where=[
        {"person": {"ids": ["u1"], "role": "assignee"}},
        {"entity": {"type": "person", "id": "p2"}},
        {"any_of": [
            {"organization": {"ids": ["o1"]}},
            {"not": {"linked_to": {"ids": ["r9"]}}},
        ]},
    ]))
    assert pushed["facts"] == {"people": ["u1", "p2"], "organizations": ["o1"], "links": ["r9"]}


def test_grouping_reads_its_edges_whole() -> None:
    assert pushdown(_q(group_by={"person_role": "assignee"}))["facts"] == {"person_edges": ["ASSIGNED_TO"]}
    assert pushdown(_q(group_by={"organization": True}))["facts"] == {"all_organizations": True}


def test_a_query_deciding_on_no_edge_has_no_facts() -> None:
    assert "facts" not in pushdown(_q(where=[{"field": "status", "in": ["OPEN"]}]))
