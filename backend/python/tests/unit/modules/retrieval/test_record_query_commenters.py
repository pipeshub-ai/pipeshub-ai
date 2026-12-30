"""The commenter role in the record query: an edge decides a match, and a missing edge decides a miss only where the
record's count says every commenter read is linked, on a type its connector declares as carrying comments."""
from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import Connectors
from app.modules.retrieval.record_fields import (
    PERSON_EDGES_TO_PERSON,
    ROLE_EDGES,
    ROLE_OF_EDGE,
    SINGLE_PERSON_ROLES,
    canonical_role,
)
from app.modules.retrieval.record_query.evaluate import (
    COMMENTERS_UNREAD_LABEL,
    ROLE_CARRIERS,
    evaluate_all,
    may_be_in_another_group,
    unassigned,
)
from app.modules.retrieval.record_query.model import RecordQuery

JIRA = Connectors.JIRA.value
GMAIL = Connectors.GOOGLE_MAIL.value
UNDECLARED = Connectors.SLACK.value


def _row(*, connector: str = JIRA, record_type: str = "TICKET", commenters: tuple[str, ...] = (),
         count: int | None = None, edges: int | None = None, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    people = [{"role": "COMMENTED_BY", "id": p, "collection": "users", "name": p, "email": None} for p in commenters]
    row = {"_key": "r1", "recordType": record_type, "connectorName": connector, "people": people,
           "organizations": [], "links": [], "commenterEdges": len(commenters) if edges is None else edges, **extra}
    if count is not None:
        row["commenterCount"] = count
    return row


def _value(where: list[dict[str, Any]], row: dict[str, Any], *, recall: bool = False) -> bool | None:
    return evaluate_all(RecordQuery.model_validate({"where": where}).where, row, recall=recall).value


def _commented_by(person: str) -> list[dict[str, Any]]:
    return [{"person": {"role": "commenter", "ids": [person]}}]


NOBODY = [{"person": {"role": "commenter", "missing": True}}]
SOMEONE = [{"person": {"role": "commenter", "missing": False}}]


def test_commenter_is_a_role_of_its_own_edge_with_an_alias() -> None:
    assert ROLE_EDGES["commenter"] == ("COMMENTED_BY",)
    assert canonical_role("commented") == "commenter" and canonical_role("Commenter") == "commenter"
    assert "commenter" not in SINGLE_PERSON_ROLES
    assert "COMMENTED_BY" in PERSON_EDGES_TO_PERSON and ROLE_OF_EDGE["COMMENTED_BY"] == "commenter"


@pytest.mark.parametrize("recall", [False, True])
def test_an_edge_to_the_person_is_a_match(recall: bool) -> None:
    assert _value(_commented_by("priya"), _row(commenters=("priya",), count=1), recall=recall) is True
    # Not read yet, but the edge is there: still a match.
    assert _value(_commented_by("priya"), _row(commenters=("priya",)), recall=recall) is True


@pytest.mark.parametrize("recall", [False, True])
def test_a_missing_edge_is_a_miss_only_when_the_count_says_every_commenter_is_linked(recall: bool) -> None:
    asked = _commented_by("priya")
    assert _value(asked, _row(commenters=("bob",), count=1), recall=recall) is False
    assert _value(asked, _row(count=0), recall=recall) is False
    # Not read: unknown, never "not a commenter".
    assert _value(asked, _row(commenters=("bob",)), recall=recall) is None
    # More commenters read than linked (a cap, an unlinked identity, an edge an older build dropped): unknown.
    assert _value(asked, _row(commenters=("bob",), count=2), recall=recall) is None
    # A count below the edges is stale (the count write failed after the edges): unknown, never "not a commenter".
    assert _value(asked, _row(commenters=("bob",), count=0), recall=recall) is None
    assert _value([{"not": asked[0]}], _row(commenters=("bob",), count=0), recall=recall) is None
    # The store's own edge count decides, not the people a capped row lists.
    assert _value(asked, _row(commenters=("bob",), count=150, edges=150), recall=recall) is False


@pytest.mark.parametrize("recall", [False, True])
def test_the_role_carriers_never_rule_a_comment_bearing_record_out(recall: bool) -> None:
    # A connector that does not write commenters yet has an exact set without TICKET:COMMENTED_BY.
    row = _row()
    row[ROLE_CARRIERS] = frozenset({"TICKET:ASSIGNED_TO"})
    assert _value(_commented_by("priya"), row, recall=recall) is None
    assert _value(NOBODY, row, recall=recall) is None


@pytest.mark.parametrize("recall", [False, True])
def test_a_type_without_comments_never_has_a_commenter(recall: bool) -> None:
    assert _value(_commented_by("priya"), _row(connector=GMAIL, record_type="MAIL"), recall=recall) is False
    assert _value(_commented_by("priya"), _row(record_type="PROJECT"), recall=recall) is False
    assert _value(SOMEONE, _row(connector=GMAIL, record_type="MAIL"), recall=recall) is False


@pytest.mark.parametrize("recall", [False, True])
def test_a_connector_that_declares_nothing_leaves_every_record_unknown(recall: bool) -> None:
    row = _row(connector=UNDECLARED, record_type="MESSAGE")
    assert _value(_commented_by("priya"), row, recall=recall) is None
    assert _value(NOBODY, row, recall=recall) is None


def test_nobody_commented_is_a_fact_only_on_a_whole_read_with_no_commenter() -> None:
    assert _value(NOBODY, _row(count=0)) is True
    assert _value(NOBODY, _row()) is None
    assert _value(NOBODY, _row(commenters=("bob",))) is False
    # Read, nobody linked, but someone commented.
    assert _value(NOBODY, _row(count=1)) is False
    assert _value(SOMEONE, _row(count=1)) is True
    assert _value(SOMEONE, _row(count=0)) is False
    assert _value(SOMEONE, _row()) is None
    # An edge the row does not list (people dropped by the request's policy) still counts.
    assert _value(SOMEONE, _row(count=1, edges=1)) is True


def test_a_negation_keeps_an_unread_record_unknown() -> None:
    not_priya = [{"not": {"person": {"role": "commenter", "ids": ["priya"]}}}]
    assert _value(not_priya, _row()) is None
    assert _value(not_priya, _row(commenters=("bob",), count=1)) is True


def test_a_query_with_no_role_matches_a_commenter_edge_and_answers_as_before_without_one() -> None:
    any_role = [{"person": {"ids": ["priya"]}}]
    assert _value(any_role, _row(commenters=("priya",), count=1)) is True
    # No edge, count absent: a miss as for every other role, not unknown (the answer carries the note instead).
    assert _value(any_role, _row()) is False


def test_grouping_by_commenter_puts_unread_records_apart() -> None:
    query = RecordQuery.model_validate({"group_by": {"person_role": "commenter"}})
    read, unread = _row(count=0), _row()
    assert not may_be_in_another_group(query, read)
    assert may_be_in_another_group(query, unread)
    assert [(g.label, g.count) for g in unassigned(query, [read, unread, unread])] == [
        ("(no commenter)", 1), (COMMENTERS_UNREAD_LABEL, 2),
    ]


def test_grouping_by_commenter_asks_whether_every_commenter_is_linked_not_whether_one_is() -> None:
    query = RecordQuery.model_validate({"group_by": {"person_role": "commenter"}})
    # Someone commented, nobody linked: not "(no commenter)".
    unlinked = _row(count=1, edges=0)
    assert may_be_in_another_group(query, unlinked)
    assert [(g.label, g.count) for g in unassigned(query, [unlinked])] == [(COMMENTERS_UNREAD_LABEL, 1)]
    # Some linked, more read: the rest may be in a group not shown.
    assert may_be_in_another_group(query, _row(commenters=("bob",), count=2))
    # A stale count below the edges is not a whole read either.
    assert may_be_in_another_group(query, _row(commenters=("bob",), count=0))
    assert not may_be_in_another_group(query, _row(commenters=("bob",), count=1))
    # A type without comments, and a connector that declares nothing.
    assert not may_be_in_another_group(query, _row(connector=GMAIL, record_type="MAIL"))
    assert may_be_in_another_group(query, _row(connector=UNDECLARED, count=0))
