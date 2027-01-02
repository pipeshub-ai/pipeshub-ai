"""``review_decision``: a pull request's review decision as GitHub's GraphQL schema names it (``PullRequestReviewDecision``:
APPROVED, CHANGES_REQUESTED, REVIEW_REQUIRED). A pull request read with none is known to have none (``reviewReadAt`` is
set); one not read (stored before the field, a missed read, another connector) is not known. ``linked_to`` with the
relation ``CLOSES`` names the issues a pull request may close, and an issue the asker cannot open names nothing."""
from __future__ import annotations

from typing import Any

import pytest

from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.record_fields import FIELDS, LIST_FIELDS, Store
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import tally
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.postgres import record_query as pg
from tests.unit.modules.retrieval.test_record_query_engine import (
    CONTEXT,
    FakeProvider,
    _row,
)


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _pull(key: str, part: dict[str, Any] | None, connector: str = "GITHUB_TEAMS") -> dict[str, Any]:
    base = {"status": "OPEN", "stateCategory": "todo", "labels": [], "milestone": None, "closedAt": None,
            "mergedAt": None, "isDraft": None, "requestedTeams": None}
    return {"_key": key, "recordType": "PULL_REQUEST", "connectorName": connector, "ticket": None,
            "pullRequest": None if part is None else {**base, **part}, "links": []}


ROWS = [
    _pull("approved", {"reviewDecision": "APPROVED", "reviewReadAt": 5}),
    _pull("changes", {"reviewDecision": "CHANGES_REQUESTED", "reviewReadAt": 5}),
    _pull("none", {"reviewDecision": None, "reviewReadAt": 5}),
    _pull("older", {}),
    _pull("mr", {}, connector="GITLAB"),
]


def found(*where: dict[str, Any]) -> tuple[list[str], dict[str, int]]:
    t = tally(q(where=list(where)), ROWS)
    return sorted(r["_key"] for r in t.matched), dict(t.unknown)


def test_the_field_reads_the_pull_request_node_lazily() -> None:
    spec = FIELDS["review_decision"]
    assert (spec.store, spec.property, spec.record_types, spec.lazy, spec.missing_is_unknown) == (
        Store.PULL_REQUEST, "reviewDecision", frozenset({"PULL_REQUEST"}), True, True)
    assert tuple(spec.values) == ("APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED")
    assert "review_decision" not in LIST_FIELDS


def test_a_decision_matches_in_any_case_and_an_unread_pull_request_is_unknown() -> None:
    assert found({"field": "review_decision", "in": ["approved"]}) == (["approved"], {"review_decision": 2})
    assert found({"field": "review_decision", "in": ["CHANGES_REQUESTED", "REVIEW_REQUIRED"]}) == (
        ["changes"], {"review_decision": 2})


def test_a_pull_request_read_with_no_decision_has_none_and_an_unread_one_is_unknown() -> None:
    assert found({"field": "review_decision", "missing": True}) == (["none"], {"review_decision": 2})


def test_a_value_outside_the_schema_is_refused() -> None:
    with pytest.raises(ValueError, match="review_decision"):
        q(where=[{"field": "review_decision", "in": ["DISMISSED"]}])


def test_the_scan_keeps_every_pull_request() -> None:
    assert "facts" not in pushdown(q(where=[{"field": "review_decision", "in": ["APPROVED"]}]))


def test_postgres_reads_both_off_the_pull_request_node() -> None:
    assert pg._PULL_REQUEST["reviewDecision"] == "reviewDecision"
    assert pg._PULL_REQUEST["reviewReadAt"] == "reviewReadAt"


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    allowed: set[str] = set()

    async def admitted(provider: object, context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in allowed)

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    return allowed


async def test_a_closing_link_to_an_issue_the_asker_cannot_open_names_nothing(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(2)]
    for row in rows:
        row["links"] = [{"id": "secret-issue", "relation": "CLOSES"}]
    readable.update(r["_key"] for r in rows)
    provider = FakeProvider(rows)
    hidden = await engine.run_record_query(
        provider, CONTEXT, q(where=[{"linked_to": {"ids": ["secret-issue"], "relation": "CLOSES"}}]))
    nothing = await engine.run_record_query(
        FakeProvider([]), CONTEXT, q(where=[{"linked_to": {"ids": ["nope"], "relation": "CLOSES"}}]))
    assert hidden.model_dump() == nothing.model_dump() and hidden.total == 0
    assert provider.calls == []


async def test_a_closing_link_to_a_readable_issue_finds_the_pull_requests_that_close_it(readable: set[str]) -> None:
    rows = [_row(i, assignee="ravi") for i in range(2)]
    rows[0]["links"] = [{"id": "issue-7", "relation": "CLOSES"}]
    rows[1]["links"] = [{"id": "issue-7", "relation": "RELATED"}]
    readable.update([r["_key"] for r in rows] + ["issue-7"])
    result = await engine.run_record_query(
        FakeProvider(rows), CONTEXT, q(where=[{"linked_to": {"ids": ["issue-7"], "relation": "CLOSES"}}]))
    assert [r["record_id"] for r in result.rows] == [rows[0]["_key"]]
