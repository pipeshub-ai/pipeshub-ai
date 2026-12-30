"""Linear's priority as the connector stores it, from payloads shaped as Linear's GraphQL API returns them.

``Issue.priority`` is a Float: 0 = No priority, 1 = Urgent, 2 = High, 3 = Medium, 4 = Low. "No priority" is stored as no
value, so the record query counts it under ``priority missing: true``; ``UNKNOWN`` is only a number Linear does not
document.
"""

from unittest.mock import MagicMock

import pytest

from app.connectors.sources.linear.priority import issue_priority
from app.models.entities import Priority
from app.modules.retrieval.record_query.evaluate import evaluate
from app.modules.retrieval.record_query.model import RecordQuery
from tests.unit.connectors.sources.linear.test_linear_connector_behaviour import (
    _issue,
    _make_connector,
    _ticket,
)


@pytest.mark.parametrize(("value", "expected"), [
    (0, None), (0.0, None),
    (1, Priority.HIGHEST), (2, Priority.HIGH), (3, Priority.MEDIUM), (4, Priority.LOW), (2.0, Priority.HIGH),
    (5, Priority.UNKNOWN), (-1, Priority.UNKNOWN), (2.5, Priority.UNKNOWN), (float("nan"), Priority.UNKNOWN),
    ("2", Priority.UNKNOWN), (True, Priority.UNKNOWN),
])
def test_each_linear_number_stores_its_priority(value: object, expected: Priority | None) -> None:
    assert issue_priority({"priority": value}, None) is expected


def test_a_payload_that_did_not_read_the_priority_keeps_the_stored_one() -> None:
    stored = _ticket(priority=Priority.LOW)
    assert issue_priority({}, stored) is Priority.LOW
    assert issue_priority({"priority": None}, stored) is Priority.LOW
    assert issue_priority({}, None) is None
    # Something that is not a stored ticket holds no priority to keep.
    assert issue_priority({}, MagicMock()) is None


def test_an_issue_with_no_priority_is_stored_with_none() -> None:
    connector = _make_connector()
    ticket = connector._transform_issue_to_ticket_record(_issue(priority=0), "team-1")
    assert ticket.priority is None
    assert "Priority" not in ticket.to_llm_context()


def test_a_priority_set_back_to_no_priority_clears_the_stored_one() -> None:
    connector = _make_connector()
    stored = _ticket(priority=Priority.HIGH)
    assert connector._transform_issue_to_ticket_record(_issue(priority=0), "team-1", stored).priority is None
    assert connector._transform_issue_to_ticket_record(_issue(priority=2), "team-1", stored).priority is Priority.HIGH


def test_an_undocumented_number_is_unknown_not_missing() -> None:
    connector = _make_connector()
    assert connector._transform_issue_to_ticket_record(_issue(priority=7), "team-1").priority is Priority.UNKNOWN


def test_a_stub_described_with_no_priority_holds_none() -> None:
    connector = _make_connector()
    stub = _ticket(external_id="parent-1", team_id="team-child", priority=Priority.MEDIUM, is_placeholder=True)
    issue = _issue(issue_id="parent-1", identifier="OPS-7", team_id="team-child", priority=0)

    assert connector._build_ancestor_stub(issue, stub).priority is None
    described = _issue(issue_id="parent-1", identifier="OPS-7", team_id="team-child", priority=2)
    assert connector._build_ancestor_stub(described, stub).priority is Priority.HIGH


def test_a_stub_not_described_carries_no_priority_even_one_stored_from_an_earlier_description() -> None:
    # The stub is filed under the child's team: a parent whose team turned private must not keep showing its priority to
    # the child team's readers, as it no longer shows its title or status.
    connector = _make_connector()
    stub = _ticket(external_id="parent-1", team_id="team-child", priority=Priority.MEDIUM, is_placeholder=True)
    issue = _issue(issue_id="parent-1", identifier="OPS-7", team_id="team-private", priority=2)

    assert connector._build_ancestor_stub(issue, stub, describe=False).priority is None
    assert connector._build_ancestor_stub(issue, MagicMock(external_record_group_id="team-child", external_record_id="parent-1",
                                                            id="node-1", version=0), describe=False).priority is None


def _row(priority: str | None) -> dict:
    return {"recordType": "TICKET", "connectorName": "LINEAR", "ticket": {"priority": priority}}


def _matches(where: dict, priority: str | None) -> bool | None:
    query = RecordQuery.model_validate({"where": [where]})
    return evaluate(query.where[0], _row(priority)).value


def test_no_priority_matches_missing_and_not_unknown() -> None:
    ticket = _make_connector()._transform_issue_to_ticket_record(_issue(priority=0), "team-1")
    stored = ticket.to_arango_record()["priority"]
    assert stored is None
    assert _matches({"field": "priority", "missing": True}, stored) is True
    assert _matches({"field": "priority", "in": ["UNKNOWN"]}, stored) is False


def test_unknown_is_not_missing() -> None:
    assert _matches({"field": "priority", "missing": True}, "UNKNOWN") is False
    assert _matches({"field": "priority", "in": ["UNKNOWN"]}, "UNKNOWN") is True
