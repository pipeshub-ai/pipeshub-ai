"""Pull requests in the record query: ``labels``, ``milestone`` and ``resolved`` read the pull request node as they read
a ticket's; ``status`` is not widened, so a pull request's state stays ``state_category``. A value a pull request's
connector does not store, or has not written, is unknown, never empty (``docs/record-query.md``, Pull requests)."""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.modules.record_index.document import build_document
from app.modules.record_index.projection import core_row
from app.modules.retrieval.carried_fields import (
    CARRIED_FIELDS,
    PULL_REQUEST_MILESTONE_CONNECTORS,
    Carries,
    carries,
)
from app.modules.retrieval.record_fields import FIELDS
from app.modules.retrieval.record_query.engine import row_view
from app.modules.retrieval.record_query.evaluate import (
    NO_VALUE,
    VALUE_UNKNOWN,
    aggregate_value,
    evaluate_all,
    field_value,
    tally,
    unassigned,
    without_group,
)
from app.modules.retrieval.record_query.model import RecordQuery, day_start_ms
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.postgres import record_query as pg
from app.services.graph_db.postgres.kg.listing import Params

DAY = 86_400_000
MAR_1 = day_start_ms("2026-03-01")
GITHUB = Connectors.GITHUB_TEAMS.value
GITLAB = Connectors.GITLAB.value


def _pull(key: str, *, connector: str = GITHUB, status: str | None = "DONE", category: str | None = "done",
          labels: list[str] | None = None, milestone: str | None = None, closed: int | None = None,
          merged: int | None = None, unwritten: tuple[str, ...] = ()) -> dict[str, Any]:
    pull: dict[str, Any] = {"status": status, "stateCategory": category, "labels": labels if labels is not None else [],
                            "milestone": milestone, "closedAt": closed, "mergedAt": merged}
    for name in unwritten:
        del pull[name]
    return {"_key": key, "recordName": key, "recordType": "PULL_REQUEST", "connectorName": connector,
            "createdAt": MAR_1, "updatedAt": MAR_1, "ticket": None, "project": None, "deal": None, "pullRequest": pull,
            "people": [], "organizations": [], "links": []}


def _ticket(key: str, *, labels: list[str] | None = None, milestone: str | None = None,
            resolved: int | None = None) -> dict[str, Any]:
    return {"_key": key, "recordName": key, "recordType": "TICKET", "connectorName": "JIRA", "createdAt": MAR_1,
            "updatedAt": MAR_1, "project": None, "deal": None, "pullRequest": None,
            "ticket": {"status": "DONE", "stateCategory": "done", "labels": labels or [], "milestone": milestone,
                       "resolvedAt": resolved},
            "people": [], "organizations": [], "links": []}


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(q(where=[cond]).where, row).value


# -- the registry


def test_labels_milestone_and_resolved_apply_to_pull_requests_and_status_does_not() -> None:
    for name in ("labels", "milestone", "resolved"):
        assert "PULL_REQUEST" in FIELDS[name].record_types and FIELDS[name].pull_requests, name
    for name in ("status", "priority", "item_type", "due", "points", "resolution_days", "component", "release"):
        assert "PULL_REQUEST" not in FIELDS[name].record_types and not FIELDS[name].pull_requests, name
    # The model is told where a pull request's state is.
    assert "state_category" in FIELDS["status"].description


def test_a_pull_request_carries_labels_and_its_node_says_so_whatever_its_type() -> None:
    assert CARRIED_FIELDS["PULL_REQUEST"]["labels"] is Carries.YES
    assert carries("labels", {"recordType": "FILE", "pullRequest": {"status": "OPEN"}}) is Carries.YES
    assert carries("component", {"recordType": "FILE", "pullRequest": {"status": "OPEN"}}) is Carries.NEVER


# -- labels


def test_a_pull_requests_labels_are_matched_as_a_tickets_are() -> None:
    labelled = _pull("p", labels=["Bug", "infra"])
    assert field_value(labelled, "labels") == ["Bug", "infra"]
    assert _verdict({"field": "labels", "in": ["bug"]}, labelled) is True
    assert _verdict({"field": "labels", "in": ["web"]}, labelled) is False
    # Synced with no labels: a miss and known to hold none.
    assert _verdict({"field": "labels", "in": ["bug"]}, _pull("n")) is False
    assert _verdict({"field": "labels", "missing": True}, _pull("n")) is True


def test_a_pull_request_node_written_without_labels_is_not_judged() -> None:
    old = _pull("old", unwritten=("labels",))
    assert field_value(old, "labels") is None
    assert _verdict({"field": "labels", "in": ["x"]}, old) is None
    assert _verdict({"field": "labels", "missing": True}, old) is None
    assert unassigned(q(group_by={"field": "labels"}), [old])[0].label == "unknown (labels not stored)"


def test_an_unscoped_labels_count_now_includes_pull_requests() -> None:
    rows = [_ticket("t", labels=["bug"]), _pull("p", labels=["bug"]), _pull("o", labels=["web"])]
    found = tally(q(where=[{"field": "labels", "in": ["bug"]}]), rows)
    assert [r["_key"] for r in found.matched] == ["t", "p"] and not found.unknown


def test_a_labels_prune_is_pushed_as_before() -> None:
    assert pushdown(q(where=[{"field": "labels", "in": ["bug"]}]))["lists"] == [{"property": "labels", "values": ["BUG"]}]


# -- milestone


@pytest.mark.parametrize("connector", [Connectors.GITHUB.value, Connectors.GITHUB_TEAMS.value])
def test_a_github_pull_requests_milestone_is_matched_and_none_is_no_milestone(connector: str) -> None:
    assert connector in PULL_REQUEST_MILESTONE_CONNECTORS
    aimed = _pull("a", connector=connector, milestone="v2.0")
    assert field_value(aimed, "milestone") == "v2.0"
    assert _verdict({"field": "milestone", "in": ["V2.0"]}, aimed) is True
    assert _verdict({"field": "milestone", "in": ["v2.0"]}, _pull("n", connector=connector)) is False
    assert _verdict({"field": "milestone", "missing": True}, _pull("n", connector=connector)) is True
    assert _verdict({"field": "milestone", "missing": True}, _pull("blank", connector=connector, milestone="")) is True
    grouped = q(group_by={"field": "milestone"})
    assert [g.key for g in unassigned(grouped, [_pull("n", connector=connector)])] == [NO_VALUE]


def test_a_gitlab_merge_requests_milestone_is_unknown_never_empty() -> None:
    assert GITLAB not in PULL_REQUEST_MILESTONE_CONNECTORS
    merge_request = _pull("mr", connector=GITLAB, status="merged")
    assert _verdict({"field": "milestone", "in": ["v2.0"]}, merge_request) is None
    assert _verdict({"field": "milestone", "missing": True}, merge_request) is None
    assert _verdict({"not": {"field": "milestone", "missing": True}}, merge_request) is None
    found = tally(q(where=[{"field": "milestone", "in": ["v2.0"]}]), [merge_request, _pull("gh", milestone="v2.0")])
    assert [r["_key"] for r in found.matched] == ["gh"] and found.unknown == {"milestone": 1}

    grouped = q(group_by={"field": "milestone"})
    rows = [merge_request, _pull("gh-none"), _pull("gh", milestone="v2.0")]
    assert [(g.key, g.label, g.count) for g in unassigned(grouped, rows)] == [
        (NO_VALUE, "(no milestone)", 1), (VALUE_UNKNOWN, "unknown (milestone not stored)", 1)]
    assert {why: [r["_key"] for r in lacking] for why, lacking in without_group(grouped, rows).items()} == {
        NO_VALUE: ["gh-none"], VALUE_UNKNOWN: ["mr"]}


def test_a_grouping_by_resolved_month_puts_a_closed_pull_request_without_dates_under_unknown() -> None:
    rows = [_pull("closed-no-date"), _pull("open", status="OPEN", category="open"), _pull("c", closed=MAR_1)]
    assert [(g.key, g.label, g.count) for g in unassigned(q(group_by={"month": "resolved"}), rows)] == [
        (NO_VALUE, "(no resolved)", 1), (VALUE_UNKNOWN, "unknown (resolved not stored)", 1)]


# -- resolved


def test_a_pull_requests_resolved_date_is_its_closed_date_else_its_merged_date() -> None:
    assert field_value(_pull("gh", closed=MAR_1 + DAY, merged=MAR_1 + DAY), "resolved") == MAR_1 + DAY
    # GitLab may leave the closed date empty on a merge.
    assert field_value(_pull("gl", connector=GITLAB, status="merged", merged=MAR_1 + 2 * DAY), "resolved") == MAR_1 + 2 * DAY
    dropped = _pull("x", status="CANCELLED", category="cancelled", closed=MAR_1 + 3 * DAY)
    assert _verdict({"field": "resolved", "from": "2026-03-04", "to": "2026-03-04"}, dropped) is True
    assert _verdict({"field": "resolved", "from": "2026-03-05"}, dropped) is False


def test_an_open_pull_request_has_no_resolved_date_even_with_an_old_closed_date() -> None:
    reopened = _pull("r", status="OPEN", category="open", closed=MAR_1)
    assert field_value(reopened, "resolved") is None
    assert _verdict({"field": "resolved", "from": "2026-01-01"}, reopened) is False
    assert _verdict({"field": "resolved", "missing": True}, reopened) is True


@pytest.mark.parametrize("category", ["done", "cancelled", None])
def test_a_closed_pull_request_without_either_date_is_not_judged(category: str | None) -> None:
    closed = _pull("c", status="locked" if category is None else "DONE", category=category)
    assert _verdict({"field": "resolved", "from": "2026-01-01"}, closed) is None
    assert _verdict({"field": "resolved", "missing": True}, closed) is None


@pytest.mark.parametrize("status", ["closed", "opened", "locked"])
def test_a_pull_request_whose_state_is_not_known_has_no_known_resolved_date(status: str) -> None:
    # A reopened request stored before categories were may still hold the date it was first closed.
    unknown = _pull("u", connector=GITLAB, status=status, category=None, closed=MAR_1, merged=MAR_1)
    assert field_value(unknown, "resolved") is None
    assert _verdict({"field": "resolved", "from": "2026-01-01"}, unknown) is None
    assert _verdict({"field": "resolved", "missing": True}, unknown) is None


@pytest.mark.parametrize("connector", [GITHUB, GITLAB])
def test_a_pull_request_whose_node_is_not_written_yet_is_unknown_for_the_three(connector: str) -> None:
    row = {**_pull("p", connector=connector), "pullRequest": None}
    for name in ("labels", "milestone", "resolved"):
        assert _verdict({"field": name, "missing": True}, row) is None, name
        assert _verdict({"field": name, "missing": False}, row) is None, name
    assert [g.key for g in unassigned(q(group_by={"field": "milestone"}), [row])] == [VALUE_UNKNOWN]
    assert [g.key for g in unassigned(q(group_by={"month": "resolved"}), [row])] == [VALUE_UNKNOWN]
    assert [g.key for g in unassigned(q(group_by={"field": "labels"}), [row])] == [VALUE_UNKNOWN]


def test_a_ticket_whose_node_is_not_written_yet_keeps_its_missing_answer() -> None:
    row = {**_ticket("t"), "ticket": None}
    assert _verdict({"field": "milestone", "missing": True}, row) is True
    assert [g.key for g in unassigned(q(group_by={"field": "milestone"}), [row])] == [NO_VALUE]


@pytest.mark.parametrize("op", ["min", "max", "avg"])
def test_an_aggregate_of_resolved_counts_a_closed_pull_request_without_dates_as_not_known(op: str) -> None:
    rows = [_pull("dated", closed=MAR_1), _pull("undated"), _pull("unknown", status="DONE", category=None),
            _pull("open", status="OPEN", category="open"), _pull("unwritten", unwritten=("closedAt", "mergedAt")),
            {**_pull("no-node"), "pullRequest": None}]
    result = aggregate_value(q(aggregate={"op": op, "field": "resolved"}), rows)
    assert result.value == MAR_1
    # Only the open one has no resolved date; the others may have one that is not written.
    assert (result.missing, result.unknown) == (1, 4)


def test_resolution_days_stays_a_ticket_field() -> None:
    assert field_value(_pull("p", closed=MAR_1 + 5 * DAY), "resolution_days") is None
    assert field_value(_ticket("t", resolved=MAR_1 + 5 * DAY), "resolution_days") == 5


# -- status and state category keep their answers


def test_a_status_condition_scoped_to_pull_requests_keeps_its_verdict_and_never_matches_a_gitlab_word() -> None:
    rows = [_pull("gh"), _pull("gl", connector=GITLAB, status="closed", category="cancelled")]
    for status in ("DONE", "CLOSED", "closed", "OPEN"):
        found = tally(q(where=[{"field": "record_type", "in": ["PULL_REQUEST"]}, {"field": "status", "in": [status]}]), rows)
        assert found.matched == [] and not found.unknown, status
        assert found.lacking == {"status": 2}, status


def test_state_category_answers_are_unchanged() -> None:
    rows = [_pull("m"), _pull("d", status="CANCELLED", category="cancelled"), _pull("g", connector=GITLAB, status="closed", category=None)]
    found = tally(q(where=[{"field": "state_category", "in": ["done"]}]), rows)
    assert [r["_key"] for r in found.matched] == ["m"] and found.no_state_category == {"closed": 1}


# -- what an answer shows, and what the record index holds


def test_a_pull_request_row_shows_the_labels_milestone_and_date_it_matched_on() -> None:
    view = row_view(_pull("p", labels=["bug"], milestone="v2.0", closed=MAR_1, merged=MAR_1))
    assert (view["labels"], view["milestone"], view["resolved"]) == (["bug"], "v2.0", "2026-03-01")


def test_the_record_index_holds_none_of_the_three_for_a_pull_request() -> None:
    node = {"_key": "p", "recordType": "PULL_REQUEST", "connectorName": GITHUB}
    type_node = {"status": "DONE", "stateCategory": "done", "labels": ["bug"], "milestone": "v2.0",
                 "closedAtTimestamp": MAR_1, "mergedAtTimestamp": MAR_1}
    row = core_row(node, type_node)
    assert row is not None and row["pullRequest"] == {"status": "DONE", "stateCategory": "done"}
    assert [field_value(row, n) for n in ("labels", "milestone", "resolved")] == [None, None, None]


def test_a_document_built_from_a_full_row_holds_none_of_the_three_for_a_pull_request() -> None:
    # The backfill builds from the record query row, which holds all three.
    doc = build_document(_pull("p", labels=["bug"], milestone="v2.0", closed=MAR_1, merged=MAR_1), org_id="org",
                         record_version=1, access={})
    assert "state_category=DONE" in doc.attr_kw
    assert not any(t.startswith(("labels=", "milestone=")) for t in doc.attr_kw)
    assert not any(e["k"] == "resolved" for e in doc.attr_date)
    ticket = build_document(_ticket("t", labels=["bug"], milestone="v2.0", resolved=MAR_1), org_id="org",
                            record_version=1, access={})
    assert {"labels=BUG", "milestone=V2.0"} <= set(ticket.attr_kw)
    assert {"k": "resolved", "v": MAR_1} in ticket.attr_date


# -- the PostgreSQL statement


def test_the_postgres_list_prune_reads_a_ticket_and_a_pull_request_only_when_the_record_has_no_ticket() -> None:
    p = Params(["org"])
    sql = pg._typed_misses(pushdown(q(where=[{"field": "labels", "in": ["bug"]}])), p)
    assert sql is not None
    tickets, pulls = CollectionNames.TICKETS.value, CollectionNames.PULLREQUESTS.value
    assert f"(w.coll = '{tickets}' OR (w.coll = '{pulls}' AND NOT EXISTS (SELECT 1 " in sql
    assert f"e.to_coll = '{tickets}'" in sql
    assert "w.doc->'labels'" in sql and "BUG" not in sql and ["BUG"] in p.values
    # Existence tests over the record's type edges and the stored list: no aggregate beside an ordering, nothing to group.
    assert sql.count("EXISTS") == 3 and "GROUP BY" not in sql.upper()
    assert not any(agg in sql.lower() for agg in ("count(", "jsonb_agg(", "array_agg(", "max(", "min("))
    assert sql.count("(") == sql.count(")")


def test_the_postgres_row_reads_a_pull_requests_labels_milestone_and_dates() -> None:
    collection, properties = pg._TYPED["pullRequest"]
    assert collection == CollectionNames.PULLREQUESTS.value
    assert properties == {"status": "status", "stateCategory": "stateCategory", "labels": "labels",
                          "milestone": "milestone", "closedAt": "closedAtTimestamp", "mergedAt": "mergedAtTimestamp",
                          "isDraft": "isDraft", "requestedTeams": "requestedTeams",
                          "reviewDecision": "reviewDecision", "reviewReadAt": "reviewReadAt"}
    row = pg._row("p", {"recordType": "PULL_REQUEST"}, {collection: {"labels": ["bug"], "closedAtTimestamp": 5}})
    assert row["pullRequest"]["labels"] == ["bug"] and row["pullRequest"]["closedAt"] == 5
    assert row["pullRequest"]["mergedAt"] is None and row["ticket"] is None


@pytest.mark.parametrize(("record_type", "part", "field"), [
    ("TICKET", "ticket", "milestone"), ("DEAL", "deal", "deal_outcome"), ("PROJECT", "project", "project_status"),
    ("PULL_REQUEST", "pullRequest", "milestone"), ("FILE", "file", "extension"), ("MAIL", "mail", "subject"),
])
def test_a_grouping_puts_a_record_without_its_node_where_missing_puts_it(record_type: str, part: str, field: str) -> None:
    # One rule for "not known": a grouping, missing and an aggregate never disagree on the same record.
    row = {"_key": "r", "recordType": record_type, "connectorName": Connectors.GITHUB.value, part: None}
    missing = _verdict({"field": field, "missing": True}, row)
    keys = [g.key for g in unassigned(q(group_by={"field": field}), [row])]
    assert keys == ([VALUE_UNKNOWN] if missing is None else [NO_VALUE]), (missing, keys)
