"""``draft`` and ``requested_team`` in the record query: read from the pull request node, which both GitHub connectors
write from the pull request listing (``draft``, ``requested_teams``). A pull request stored before they were written,
or by a connector that does not write them, is unknown for both, never FALSE or "no team"."""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.modules.record_index.document import build_document
from app.modules.retrieval.record_fields import FIELDS, LIST_FIELDS, Store
from app.modules.retrieval.record_query.evaluate import (
    NO_VALUE,
    VALUE_UNKNOWN,
    evaluate_all,
    field_value,
    without_group,
)
from app.modules.retrieval.record_query.model import RecordQuery, day_start_ms
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.postgres import record_query as pg

MAR_1 = day_start_ms("2026-03-01")
GITHUB = Connectors.GITHUB_TEAMS.value
_UNSET = object()


def _pull(key: str, *, connector: str = GITHUB, draft: Any = _UNSET, teams: Any = _UNSET) -> dict[str, Any]:  # noqa: ANN401
    pull: dict[str, Any] = {"status": "OPEN", "stateCategory": "open", "labels": []}
    if draft is not _UNSET:
        pull["isDraft"] = draft
    if teams is not _UNSET:
        pull["requestedTeams"] = teams
    return {"_key": key, "recordName": key, "recordType": "PULL_REQUEST", "connectorName": connector,
            "createdAt": MAR_1, "updatedAt": MAR_1, "ticket": None, "project": None, "deal": None, "pullRequest": pull,
            "people": [], "organizations": [], "links": []}


def _ticket(key: str) -> dict[str, Any]:
    return {"_key": key, "recordName": key, "recordType": "TICKET", "connectorName": "JIRA", "createdAt": MAR_1,
            "updatedAt": MAR_1, "project": None, "deal": None, "pullRequest": None,
            "ticket": {"status": "OPEN", "stateCategory": "open", "labels": []},
            "people": [], "organizations": [], "links": []}


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(q(where=[cond]).where, row).value


def test_both_fields_are_pull_request_fields_found_by_name() -> None:
    for name, prop in (("draft", "isDraft"), ("requested_team", "requestedTeams")):
        spec = FIELDS[name]
        assert (spec.store, spec.property, spec.record_types) == (Store.PULL_REQUEST, prop, frozenset({"PULL_REQUEST"}))
        assert spec.lazy and spec.missing_is_unknown, name
    assert FIELDS["draft"].flag and FIELDS["requested_team"].multi
    # Decided in the evaluator: no store's ticket-list prune reads them.
    assert "requested_team" not in LIST_FIELDS


@pytest.mark.parametrize(("stored", "want", "true", "false"), [
    (True, "TRUE", True, False), (False, "FALSE", False, True), (None, None, None, None), (_UNSET, None, None, None),
])
def test_draft_is_read_from_the_pull_request_node_and_unknown_when_not_written(
        stored: Any, want: str | None, true: bool | None, false: bool | None) -> None:  # noqa: ANN401
    row = _pull("p", draft=stored)
    assert field_value(row, "draft") == want
    assert _verdict({"field": "draft", "in": ["TRUE"]}, row) is true
    assert _verdict({"field": "draft", "in": ["FALSE"]}, row) is false


def test_a_pull_request_of_a_connector_that_writes_no_draft_is_unknown() -> None:
    row = _pull("mr", connector=Connectors.GITLAB.value)
    assert _verdict({"field": "draft", "in": ["FALSE"]}, row) is None
    assert _verdict({"field": "draft", "missing": True}, row) is None


def test_a_ticket_never_holds_either_field() -> None:
    row = _ticket("t")
    assert field_value(row, "draft") is None and field_value(row, "requested_team") is None
    assert _verdict({"field": "draft", "in": ["TRUE"]}, row) is False
    assert _verdict({"field": "requested_team", "in": ["web"]}, row) is False


def test_requested_teams_match_by_name_and_an_empty_list_is_no_team() -> None:
    asked = _pull("p", teams=["Web Platform", "security"])
    none = _pull("n", teams=[])
    assert field_value(asked, "requested_team") == ["Web Platform", "security"]
    assert _verdict({"field": "requested_team", "in": ["web platform"]}, asked) is True
    assert _verdict({"field": "requested_team", "in": ["docs"]}, asked) is False
    assert _verdict({"field": "requested_team", "in": ["docs"]}, none) is False
    assert _verdict({"field": "requested_team", "missing": True}, none) is True


def test_requested_teams_not_written_are_unknown_never_no_team() -> None:
    older = _pull("old")
    assert field_value(older, "requested_team") is None
    assert _verdict({"field": "requested_team", "in": ["web"]}, older) is None
    assert _verdict({"field": "requested_team", "missing": True}, older) is None


def test_a_grouping_puts_a_pull_request_without_the_fields_under_unknown() -> None:
    rows = [_pull("a", draft=True, teams=[]), _pull("b")]
    for name in ("draft", "requested_team"):
        by_why = {why: sorted(r["_key"] for r in lacking)
                  for why, lacking in without_group(q(group_by={"field": name}), rows).items()}
        assert by_why.get(VALUE_UNKNOWN) == ["b"], name
        assert "b" not in by_why.get(NO_VALUE, [])


def test_neither_field_is_pushed_to_a_store() -> None:
    pushed = pushdown(q(where=[{"field": "draft", "in": ["TRUE"]}, {"field": "requested_team", "in": ["web"]}]))
    assert "lists" not in pushed


def test_the_record_index_holds_neither_field() -> None:
    # Documents projected before the fields were written hold none, which an index-served filter would read as none.
    doc = build_document(_pull("p", draft=True, teams=["web"]), org_id="org", record_version=1, access={})
    assert not any(t.startswith(("draft=", "requested_team=")) for t in doc.attr_kw)


def test_the_postgres_row_reads_both_from_the_pull_request_node() -> None:
    collection, properties = pg._TYPED["pullRequest"]
    assert properties["isDraft"] == "isDraft" and properties["requestedTeams"] == "requestedTeams"
    row = pg._row("p", {"recordType": "PULL_REQUEST"}, {collection: {"isDraft": True, "requestedTeams": ["web"]}})
    assert (row["pullRequest"]["isDraft"], row["pullRequest"]["requestedTeams"]) == (True, ["web"])
    assert CollectionNames.PULLREQUESTS.value == collection
