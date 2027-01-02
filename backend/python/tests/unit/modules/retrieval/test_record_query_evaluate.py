"""The record query model and the evaluator every engine result comes from."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.modules.retrieval.record_fields import holds_one_person_in_role
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.evaluate import (
    NO_VALUE,
    ROLE_CARRIERS,
    VALUE_UNKNOWN,
    aggregate_value,
    evaluate_all,
    field_value,
    groups,
    may_be_in_another_group,
    tally,
    unassigned,
)
from app.modules.retrieval.record_query.model import RecordQuery, day_start_ms

MAR_1 = day_start_ms("2026-03-01")
DAY = 86_400_000


def _ticket(key: str, *, status: str | None = "OPEN", priority: str | None = "HIGH", created: int = MAR_1,
            resolved: int | None = None, people: list | None = None, orgs: list | None = None) -> dict:
    return {
        "_key": key, "recordName": key, "recordType": "TICKET", "connectorName": "ZENDESK",
        "recordGroupId": "queue", "createdAt": created, "updatedAt": created,
        "ticket": {"status": status, "priority": priority, "resolvedAt": resolved},
        "people": people or [], "organizations": orgs or [], "links": [],
    }


def _deal(key: str, amount: float | None, *, closed: bool | None = True, won: bool = True) -> dict:
    return {
        "_key": key, "recordName": key, "recordType": "DEAL", "connectorName": "SALESFORCE",
        "recordGroupId": "acct", "createdAt": MAR_1, "updatedAt": MAR_1,
        "deal": {"amount": amount, "isClosed": closed, "isWon": won, "closeDate": "2026-03-20"},
        "people": [{"role": "OWNED_BY", "id": "leila", "name": "Leila Brandt"}], "organizations": [], "links": [],
    }


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


# -- the model


def test_a_number_bound_that_is_not_a_finite_number_is_refused_before_the_scan() -> None:
    for bad in ("USD 100", "nan", "inf"):
        with pytest.raises(ValidationError, match="bounds are numbers"):
            q(where=[{"field": "amount", "from": bad}])
    assert q(where=[{"field": "amount", "from": 0, "to": "100"}]).where


def test_a_query_names_only_declared_fields_values_and_roles() -> None:
    with pytest.raises(ValidationError, match="fields: amount"):
        q(where=[{"field": "colour", "in": ["red"]}])
    with pytest.raises(ValidationError, match="values: NEW"):
        q(where=[{"field": "status", "in": ["opened"]}])
    with pytest.raises(ValidationError, match="roles: assignee"):
        q(where=[{"person": {"role": "sponsor", "ids": ["p"]}}])


def test_each_field_kind_takes_its_own_operator() -> None:
    with pytest.raises(ValidationError, match='takes "from"'):
        q(where=[{"field": "created", "in": ["2026"]}])
    with pytest.raises(ValidationError, match='takes "in"'):
        q(where=[{"field": "status", "from": "OPEN"}])
    with pytest.raises(ValidationError, match="needs a number field"):
        q(aggregate={"op": "sum", "field": "status"})


@pytest.mark.parametrize("held", [
    {"latest_months": True}, {"_latest_months": True}, {"keep_latest_months": True},
    {"group_by": {"month": "created", "latest_months": True}},
])
def test_a_query_that_names_the_latest_months_is_refused(held: dict) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        q(**{"group_by": {"month": "created"}, **held})


@pytest.mark.parametrize("group_by", [None, {"field": "status"}, {"person_role": "assignee"}])
def test_only_a_grouping_by_month_keeps_its_latest_months(group_by: dict | None) -> None:
    query = q(group_by=group_by)
    with pytest.raises(ValueError, match="grouping by month"):
        query.keep_latest_months()
    assert query.latest_months is False


def test_a_grouping_by_a_source_field_tells_every_record_of_every_source() -> None:
    key = "jira/customfield_1"
    one, two, absent, unread, elsewhere = (_ticket(k) for k in ("one", "two", "absent", "unread", "elsewhere"))
    one[attr.VALUES], two[attr.VALUES], absent[attr.ABSENT], unread[attr.UNKNOWN] = {key: "High"}, {key: ["A", "B"]}, {key}, {key}
    rows = [one, two, absent, unread, elsewhere]
    query = q(group_by={"field": key})
    assert sorted((g.label, g.count) for g in groups(query, rows)) == [("A", 1), ("B", 1), ("High", 1)]
    # The unread record may hold any value: told apart from the one that holds none, and both from another source's
    # record, which is outside the key.
    assert [(g.label, g.count) for g in unassigned(query, rows)] == [
        (f"(no {key})", 1), (f"unknown ({key} not read)", 1), (f"({key} does not apply)", 1)]


def test_nobody_in_a_role_the_source_writes_is_no_group_not_known() -> None:
    query = q(group_by={"person_role": "assignee"})
    nobody = {**_ticket("t1"), "people": []}
    assert [may_be_in_another_group(query, {**nobody, ROLE_CARRIERS: frozenset(pairs)})
            for pairs in (["TICKET:ASSIGNED_TO"], ["TICKET:REPORTED_BY"])] == [False, True]


def test_a_source_field_not_read_yet_may_put_a_record_in_a_group_not_known() -> None:
    key = "jira/customfield_1"
    query = q(group_by={"field": key})
    known, absent, unread = (_ticket(k) for k in ("known", "absent", "unread"))
    known[attr.VALUES], absent[attr.ABSENT], unread[attr.UNKNOWN] = {key: "High"}, {key}, {key}
    assert [may_be_in_another_group(query, row) for row in (known, absent, unread)] == [False, False, True]


def test_an_entity_condition_must_be_top_level() -> None:
    q(where=[{"entity": {"type": "topic", "id": "t1"}}])
    with pytest.raises(ValidationError, match="top-level"):
        q(where=[{"any_of": [{"entity": {"type": "topic", "id": "t1"}}, {"field": "status", "in": ["OPEN"]}]}])


def test_limits_bound_what_one_call_returns() -> None:
    with pytest.raises(ValidationError):
        q(limit=51)
    with pytest.raises(ValidationError):
        q(top=21)


# -- three-valued conditions


def test_a_synced_record_without_the_field_is_a_miss_named_as_lacking_and_one_not_written_yet_is_unknown() -> None:
    query = q(where=[{"field": "status", "in": ["OPEN"]}])
    unwritten = {**_ticket("d"), "ticket": None}
    found = tally(query, [_ticket("a"), _ticket("b", status="RESOLVED"), _ticket("c", status=None), unwritten])
    assert [r["_key"] for r in found.matched] == ["a"]
    assert (found.unknown, found.lacking) == ({"status": 1}, {"status": 1})


def test_not_keeps_unknown_unknown_and_turns_a_missing_value_into_a_match() -> None:
    negated = q(where=[{"not": {"field": "status", "in": ["OPEN"]}}]).where
    assert evaluate_all(negated, {**_ticket("c"), "ticket": None}).value is None
    assert evaluate_all(negated, _ticket("c", status=None)).value is True


def test_any_of_is_true_when_one_part_is_even_if_another_is_unknown() -> None:
    row = _ticket("c", status=None, priority="HIGHEST")
    query = q(where=[{"any_of": [{"field": "status", "in": ["OPEN"]}, {"field": "priority", "in": ["highest"]}]}])
    assert evaluate_all(query.where, row).value is True


def test_all_of_is_false_when_one_part_is_even_if_another_is_unknown() -> None:
    row = _ticket("c", status=None, priority="LOW")
    query = q(where=[{"field": "status", "in": ["OPEN"]}, {"field": "priority", "in": ["HIGH"]}])
    assert evaluate_all(query.where, row).value is False


def test_dates_are_whole_days_both_inclusive() -> None:
    query = q(where=[{"field": "created", "from": "2026-03-01", "to": "2026-03-01"}])
    rows = [_ticket("start", created=MAR_1), _ticket("end", created=MAR_1 + DAY - 1), _ticket("next", created=MAR_1 + DAY)]
    assert [r["_key"] for r in tally(query, rows).matched] == ["start", "end"]


def test_resolution_days_counts_calendar_days_and_is_unknown_while_open() -> None:
    assert field_value(_ticket("a", created=MAR_1 + 3_600_000, resolved=MAR_1 + 2 * DAY), "resolution_days") == 2
    assert field_value(_ticket("b"), "resolution_days") is None


def test_a_person_matches_only_in_the_role_asked() -> None:
    row = _ticket("a", people=[{"role": "ASSIGNED_TO", "id": "ravi", "name": "Ravi"},
                               {"role": "REPORTED_BY", "id": "hiro", "name": "Hiro"}])
    assert evaluate_all(q(where=[{"person": {"role": "assignee", "ids": ["ravi"]}}]).where, row).value is True
    assert evaluate_all(q(where=[{"person": {"role": "assignee", "ids": ["hiro"]}}]).where, row).value is False
    assert evaluate_all(q(where=[{"person": {"ids": ["hiro"]}}]).where, row).value is True


# -- aggregates and groups


def test_deal_outcome_and_sums_skip_unknown_amounts() -> None:
    rows = [_deal("w", 48_000), _deal("l", 30_000, won=False), _deal("o", 9_000, closed=False), _deal("x", None)]
    assert [field_value(r, "deal_outcome") for r in rows] == ["WON", "LOST", "OPEN", "WON"]
    query = q(where=[{"field": "deal_outcome", "in": ["WON"]}], aggregate={"op": "sum", "field": "amount"})
    matched = tally(query, rows).matched
    assert aggregate_value(query, matched) == (48_000.0, 1, 0)


def test_groups_rank_by_count_and_a_row_counts_for_each_person() -> None:
    rows = [
        _ticket("a", people=[{"role": "ASSIGNED_TO", "id": "ravi", "name": "Ravi"}]),
        _ticket("b", people=[{"role": "ASSIGNED_TO", "id": "ravi", "name": "Ravi"},
                             {"role": "ASSIGNED_TO", "id": "ama", "name": "Ama"}]),
        _ticket("c", people=[{"role": "REPORTED_BY", "id": "ama", "name": "Ama"}]),
    ]
    out = groups(q(group_by={"person_role": "assignee"}), rows)
    assert [(g.key, g.count) for g in out] == [("ravi", 2), ("ama", 1)]
    by_month = groups(q(group_by={"month": "created"}), rows)
    assert [(g.key, g.count) for g in by_month] == [("2026-03", 3)]


def test_people_group_as_one_person_per_email_and_once_per_row(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HIDE_EMAIL", raising=False)
    member = {"role": "ASSIGNED_TO", "collection": "users"}
    rows = [
        _ticket("a", people=[{**member, "id": "ravi", "name": "Ravi", "email": "ravi@x.io"},
                             {**member, "id": "ravi-2", "name": "", "email": "Ravi@X.io"}]),
        _ticket("b", people=[{**member, "id": "ravi-2", "name": None, "email": "ravi@x.io"}]),
        _ticket("c", people=[{**member, "id": "nomail", "name": "Nomail", "email": None},
                             {**member, "id": "nomail-2", "name": "Nomail", "email": None}]),
    ]
    out = groups(q(group_by={"person_role": "assignee"}), rows)
    # Two people of one name are told apart by their id (docs/record-query.md, "Person labels").
    assert [(g.key, g.label, g.count) for g in out] == [
        ("ravi", "Ravi (ravi@x.io)", 2), ("nomail", "Nomail (id nomail)", 1), ("nomail-2", "Nomail (id nomail-2)", 1),
    ]


def test_a_record_without_the_grouped_field_is_in_no_group() -> None:
    rows = [_ticket("a", status="OPEN"), _ticket("b", status="OPEN"), _ticket("c", status=None)]
    assert [(g.key, g.count) for g in groups(q(group_by={"field": "status"}), rows)] == [("OPEN", 2)]


def test_a_container_condition_is_scope_and_must_be_top_level() -> None:
    # The provider selects records in nested groups too; the evaluator, which
    # sees only a record's own group, must not reject them.
    query = q(where=[{"field": "container", "in": ["parent-group"]}])
    nested = _ticket("a")
    nested["recordGroupId"] = "child-group"
    assert [r["_key"] for r in tally(query, [nested]).matched] == ["a"]
    with pytest.raises(ValidationError, match="top-level"):
        q(where=[{"any_of": [{"field": "container", "in": ["g"]}, {"field": "status", "in": ["OPEN"]}]}])


# -- records not classified yet (classify on first use)


def _classified(key: str, status: str | None, *, topics: list[str] = (), orgs: list[str] = ()) -> dict:
    row = _ticket(key, orgs=[{"id": o, "name": o} for o in orgs])
    row["extractionStatus"] = status
    row["entities"] = [{"type": "topic", "id": t} for t in topics]
    return row


@pytest.mark.parametrize("status", ["NOT_STARTED", "QUEUED", "IN_PROGRESS", None])
def test_a_record_not_classified_yet_is_unknown_for_a_topic_never_a_miss(status: str | None) -> None:
    query = q(where=[{"entity": {"type": "topic", "id": "payments"}}])
    found = tally(query, [_classified("a", status), _classified("b", "COMPLETED"),
                          _classified("c", status, topics=["payments"])])
    assert [r["_key"] for r in found.matched] == ["c"]
    assert found.unknown == {"classification": 1}


@pytest.mark.parametrize("status", ["COMPLETED", "SKIPPED"])
def test_a_classified_record_without_the_topic_is_a_miss(status: str) -> None:
    query = q(where=[{"entity": {"type": "topic", "id": "payments"}}])
    assert evaluate_all(query.where, _classified("a", status)).value is False


def test_an_exact_entity_is_decided_by_the_provider_whatever_the_classification() -> None:
    query = q(where=[{"entity": {"type": "record_group", "id": "queue"}}])
    assert evaluate_all(query.where, _classified("a", "NOT_STARTED")).value is True


def test_an_organisation_a_record_not_classified_yet_lacks_is_unknown() -> None:
    query = q(where=[{"organization": {"ids": ["acme"]}}])
    rows = [_classified("pending", "NOT_STARTED"), _classified("done", "COMPLETED"),
            _classified("linked", "NOT_STARTED", orgs=["acme"])]
    found = tally(query, rows)
    assert [r["_key"] for r in found.matched] == ["linked"]
    assert found.unknown == {"classification": 1}
    negated = tally(q(where=[{"not": {"organization": {"ids": ["acme"]}}}]), rows)
    assert [r["_key"] for r in negated.matched] == ["done"] and negated.unknown == {"classification": 1}


def test_the_rows_left_unknown_for_classification_are_kept_up_to_a_bound() -> None:
    query = q(where=[{"entity": {"type": "topic", "id": "payments"}}])
    rows = [_classified(f"r{i}", "NOT_STARTED") for i in range(5)]
    found = tally(query, rows, keep_not_classified=3)
    assert [r["_key"] for r in found.not_classified] == ["r0", "r1", "r2"]
    assert found.unknown == {"classification": 5}


def test_a_record_whose_classification_failed_is_unknown_for_its_own_reason() -> None:
    rows = [_classified("failed", "FAILED"), _classified("waiting", "NOT_STARTED"), _classified("done", "COMPLETED"),
            _classified("failed_linked", "FAILED", topics=["payments"], orgs=["acme"])]
    topic = tally(q(where=[{"entity": {"type": "topic", "id": "payments"}}]), rows, keep_not_classified=10)
    assert [r["_key"] for r in topic.matched] == ["failed_linked"]
    assert topic.unknown == {"classification": 1, "classification_failed": 1}
    # Only records still waiting are handed to first use: a failed one would be retried forever.
    assert [r["_key"] for r in topic.not_classified] == ["waiting"]
    org = tally(q(where=[{"organization": {"ids": ["acme"]}}]), rows)
    assert org.unknown == {"classification": 1, "classification_failed": 1}


def test_grouping_by_organisation_never_drops_a_record_it_cannot_place() -> None:
    rows = [_classified("acme1", "COMPLETED", orgs=["acme"]), _classified("acme2", "NOT_STARTED", orgs=["acme"]),
            _classified("waiting", "NOT_STARTED"), _classified("queued", "QUEUED"),
            _classified("failed", "FAILED"), _classified("none", "COMPLETED")]
    query = q(group_by={"organization": True})
    real = groups(query, rows)
    others = unassigned(query, rows)
    assert [(g.label, g.count) for g in real] == [("acme", 2)]
    assert [(g.key, g.label, g.count) for g in others] == [
        ("no_organization", "(no organization)", 1),
        ("classification", "unknown (not classified yet)", 2),
        ("classification_failed", "unknown (classification failed)", 1),
    ]
    # One organisation a record at most, so every record is in exactly one line.
    assert sum(g.count for g in real + others) == len(rows)
    assert unassigned(q(group_by={"field": "status"}), rows) == []


@pytest.mark.parametrize("group_by", [{"field": "status"}, {"month": "resolved"}, {"person_role": "assignee"}])
def test_a_record_without_the_grouped_value_is_reported_apart_so_groups_add_up(group_by: dict) -> None:
    rows = [
        _ticket("a", status="OPEN", resolved=MAR_1, people=[{"role": "ASSIGNED_TO", "id": "ravi", "name": "Ravi"}]),
        _ticket("b", status=None),
    ]
    query = q(group_by=group_by)
    real, others = groups(query, rows), unassigned(query, rows)
    name = next(iter(group_by.values()))
    # With no role carriers on the row, nobody in the role is not known, never "(no assignee)".
    expected = (VALUE_UNKNOWN, f"unknown ({name} not known)", 1) if "person_role" in group_by else (NO_VALUE, f"(no {name})", 1)
    assert [(g.key, g.label, g.count) for g in others] == [expected]
    assert sum(g.count for g in real + others) == len(rows)


def test_a_grouping_by_person_tells_somebody_named_and_not_linked_from_nobody() -> None:
    linked = _ticket("a", people=[{"role": "ASSIGNED_TO", "id": "ravi", "name": "Ravi"}])
    named, nobody = _ticket("b"), _ticket("c")
    for row in (linked, named, nobody):
        row["assigneeStated"] = row is not nobody
    query, known = q(group_by={"person_role": "assignee"}), {ROLE_CARRIERS: frozenset({"TICKET:ASSIGNED_TO"})}
    others = unassigned(query, [{**row, **known} for row in (linked, named, nobody)])
    assert [(g.key, g.label, g.count) for g in others] == [
        ("no_value", "(no assignee)", 1), ("named_only", "(assignee named, not linked)", 1)]
    # Of a connector not checked yet nobody knows whether a ticket nobody is linked to has none; a named one is told either way.
    assert [(g.label, g.count) for g in unassigned(query, [linked, named, nobody])] == [
        ("(assignee named, not linked)", 1), ("unknown (assignee not known)", 1)]
    # Whoever is named there may be a person of a group of their own.
    assert [may_be_in_another_group(query, {**row, **known}) for row in (linked, named, nobody)] == [False, True, False]


def test_with_no_role_asked_another_persons_role_does_not_rule_out_a_hit_in_recall() -> None:
    row = _ticket("a", people=[{"role": "REPORTED_BY", "id": "bob", "name": "Bob"}])
    any_role = q(where=[{"person": {"ids": ["priya"]}}]).where
    as_reporter = q(where=[{"person": {"role": "reporter", "ids": ["priya"]}}]).where
    assert evaluate_all(any_role, row, recall=True).value is None
    assert evaluate_all(as_reporter, row, recall=True).value is False
    assert evaluate_all(any_role, row).value is False


@pytest.mark.parametrize("role,edge", [("recipient", "ADDRESSED_TO"), ("assignee", "ASSIGNED_TO"),
                                       ("shared_with", "SHARED_WITH"), ("reviewer", "REVIEWED_BY")])
def test_someone_else_in_a_role_that_holds_many_people_does_not_rule_out_a_hit_in_recall(role: str, edge: str) -> None:
    row = _ticket("a", people=[{"role": edge, "id": "bob", "name": "Bob"}])
    asked = q(where=[{"person": {"role": role, "ids": ["priya"]}}]).where
    assert evaluate_all(asked, row, recall=True).value is None
    assert evaluate_all(asked, row).value is False
    found = q(where=[{"person": {"role": role, "ids": ["bob"]}}]).where
    assert evaluate_all(found, row, recall=True).value is True


def test_two_people_in_a_one_person_role_rule_no_one_out_in_recall() -> None:
    """Edges written before the writer held a one-person role to one person: the role then says nothing about who
    else may hold it, so it decides only by an exact match."""
    row = _ticket("a", people=[{"role": "AUTHORED_BY", "id": "ann", "name": "Ann"},
                               {"role": "AUTHORED_BY", "id": "bob", "name": "Bob"}])
    asked = q(where=[{"person": {"role": "author", "ids": ["priya"]}}]).where
    assert evaluate_all(asked, row, recall=True).value is None
    assert evaluate_all(asked, row).value is False
    assert evaluate_all(q(where=[{"person": {"role": "author", "ids": ["bob"]}}]).where, row, recall=True).value is True


def test_a_chat_record_with_one_linked_writer_does_not_rule_out_another_writer_in_recall() -> None:
    """A Slack record is a run of messages by several writers, each an author: one linked author says nothing of
    another writer whose edge was missed."""
    row = {**_ticket("a", people=[{"role": "AUTHORED_BY", "id": "ann", "name": "Ann"}]),
           "recordType": "MESSAGE", "connectorName": "SLACK", "ticket": {}}
    asked = q(where=[{"person": {"role": "author", "ids": ["priya"]}}]).where
    assert evaluate_all(asked, row, recall=True).value is None
    assert evaluate_all(asked, row).value is False
    mail = {**row, "recordType": "MAIL", "connectorName": "GMAIL"}
    assert evaluate_all(asked, mail, recall=True).value is False


def test_the_one_person_roles_are_the_ones_the_writer_holds_to_one_person() -> None:
    from app.connectors.core.base.data_processor.record_people import (
        SINGLE_PERSON_EDGES,
    )
    from app.modules.retrieval.record_fields import ROLE_EDGES, SINGLE_PERSON_ROLES

    assert SINGLE_PERSON_ROLES == {"reporter", "creator", "author", "editor", "lead"}
    assert {e for r in SINGLE_PERSON_ROLES for e in ROLE_EDGES[r]} == {e.value for e in SINGLE_PERSON_EDGES}


class TestRoleCarriers:
    from app.modules.retrieval.record_query.evaluate import ROLE_CARRIERS

    def _row(self, record_type: str, carriers: frozenset[str] | None) -> dict:
        row = {"recordType": record_type, "people": []}
        if carriers is not None:
            row[self.ROLE_CARRIERS] = carriers
        return row

    def _verdict(self, row: dict):  # noqa: ANN202
        from app.modules.retrieval.record_query.evaluate import evaluate_all
        from app.modules.retrieval.record_query.model import RecordQuery

        query = RecordQuery.model_validate({"where": [{"person": {"role": "assignee", "ids": ["p1"]}}]})
        return evaluate_all(query.where, row, recall=True).value

    def test_a_type_that_never_carries_the_role_is_a_miss(self) -> None:
        assert self._verdict(self._row("MAIL", frozenset({"TICKET:ASSIGNED_TO"}))) is False

    def test_a_type_that_carries_it_is_a_miss_with_nobody_in_it_and_unknown_with_somebody_else(self) -> None:
        row = {**self._row("TICKET", frozenset({"TICKET:ASSIGNED_TO"})), "assigneeStated": False}
        assert self._verdict(row) is False  # its source names nobody, which is an answer
        assert self._verdict({**row, "people": [{"role": "ASSIGNED_TO", "id": "p2"}]}) is None  # several may be assigned

    def test_without_carriers_it_is_unknown(self) -> None:
        assert self._verdict(self._row("MAIL", None)) is None


def _due_ticket(key: str, due: int | None, priority: str = "HIGH") -> dict:
    return {"_key": key, "recordType": "TICKET", "connectorName": "JIRA", "people": [], "organizations": [],
            "links": [], "ticket": {"status": "OPEN", "priority": priority, "dueAt": due}}


def test_a_ticket_with_no_due_date_is_a_miss_for_a_due_range_and_a_match_for_no_due_date() -> None:
    rows = [_due_ticket("past", 1_765_000_000_000), _due_ticket("none_a", None), _due_ticket("none_b", None),
            _due_ticket("low", None, priority="LOW")]
    past = RecordQuery.model_validate({"where": [{"field": "priority", "in": ["HIGH"]},
                                                 {"field": "due", "to": "2026-12-19"}]})
    found = tally(past, rows)
    assert [r["_key"] for r in found.matched] == ["past"]
    # A miss, never unknown; still said: the two high tickets lack a due date.
    assert found.unknown == {} and found.lacking == {"due": 2}
    no_due = RecordQuery.model_validate({"where": [{"field": "due", "missing": True}]})
    assert [r["_key"] for r in tally(no_due, rows).matched] == ["none_a", "none_b", "low"]
    not_past = RecordQuery.model_validate({"where": [{"not": {"field": "due", "to": "2026-12-19"}}]})
    assert [r["_key"] for r in tally(not_past, rows).matched] == ["none_a", "none_b", "low"]
    assert evaluate_all(past.where, {**rows[1], "ticket": None}).value is None


@pytest.mark.parametrize(("cond", "row"), [
    ({"field": "resolution_days", "from": 1}, {**_ticket("t"), "ticket": None}),
    ({"field": "deal_outcome", "in": ["WON"]}, {**_deal("d", 10.0), "deal": None}),
])
def test_a_derived_field_is_unknown_until_the_node_it_is_computed_from_is_written(cond: dict, row: dict) -> None:
    assert evaluate_all(q(where=[cond]).where, row).value is None
    assert evaluate_all(q(where=[{"not": cond}]).where, row).value is None


@pytest.mark.parametrize(("cond", "row"), [
    ({"field": "resolution_days", "from": 1}, _ticket("open")),
    ({"field": "deal_outcome", "in": ["WON"]}, _deal("d", 10.0, closed=None)),
])
def test_a_derived_field_whose_inputs_are_written_but_empty_is_a_miss(cond: dict, row: dict) -> None:
    verdict = evaluate_all(q(where=[cond]).where, row)
    assert (verdict.value, verdict.absent) == (False, frozenset({cond["field"]}))


def test_every_derived_field_names_the_node_it_is_computed_from() -> None:
    from app.modules.retrieval.record_fields import FIELDS, Store
    from app.modules.retrieval.record_query.evaluate import DERIVED_INPUT_NODE

    assert {f.name for f in FIELDS.values() if f.store is Store.DERIVED} == set(DERIVED_INPUT_NODE)


def test_a_negated_condition_says_how_many_it_matched_only_for_having_no_value() -> None:
    rows = [_due_ticket("past", 1_765_000_000_000), _due_ticket("later", 1_900_000_000_000),
            _due_ticket("none_a", None), _due_ticket("none_b", None)]
    not_past = q(where=[{"not": {"field": "due", "to": "2026-12-19"}}])
    found = tally(not_past, rows)
    assert [r["_key"] for r in found.matched] == ["later", "none_a", "none_b"]
    assert found.included == {"due": 2}
    either = q(where=[{"any_of": [{"not": {"field": "due", "to": "2026-12-19"}}, {"field": "priority", "in": ["HIGH"]}]}])
    # Matched on priority too: not counted as included for its missing due date.
    assert tally(either, rows).included == {}


class TestChatRecordWithNoAuthorEdge:
    """A Slack chat record names every writer as author, but only writers that resolve to a person get an edge (an app
    or a stranger from another workspace does not). So no author edge is unknown on it, whatever its connector
    carries. Another source's message names one author: no edge there is no author."""

    CARRIERS = frozenset({"MESSAGE:AUTHORED_BY", "MAIL:AUTHORED_BY"})

    def _row(self, record_type: str, people: list[dict] | None = None, connector: str = "SLACK WORKSPACE") -> dict:
        return {"_key": "r", "recordType": record_type, "connectorName": connector, "people": people or [],
                ROLE_CARRIERS: self.CARRIERS}

    @pytest.mark.parametrize("connector", ["SLACK", "SLACK WORKSPACE"])
    def test_both_slack_connectors_hold_several_authors(self, connector: str) -> None:
        assert holds_one_person_in_role("author", "MESSAGE", connector) is False
        assert self._value(self._row("MESSAGE", connector=connector), missing=True) is None

    def test_a_custom_source_message_holds_one_author_and_no_edge_is_no_author(self) -> None:
        row = self._row("MESSAGE", connector="CUSTOM SOURCE")
        assert holds_one_person_in_role("author", "MESSAGE", "CUSTOM SOURCE") is True
        assert (self._value(row, missing=True), self._value(row, missing=False)) == (True, False)
        query = q(group_by={"person_role": "author"})
        assert may_be_in_another_group(query, row) is False
        ann = [{"role": "AUTHORED_BY", "id": "ann", "name": "Ann"}]
        assert may_be_in_another_group(query, self._row("MESSAGE", ann, connector="CUSTOM SOURCE")) is False
        lines = {g.key: g.count for g in unassigned(query, [row])}
        assert lines == {NO_VALUE: 1}

    def _value(self, row: dict, *, missing: bool) -> bool | None:
        return evaluate_all(q(where=[{"person": {"role": "author", "missing": missing}}]).where, row).value

    def test_author_missing_never_matches_a_chat_record_from_absence(self) -> None:
        row = self._row("MESSAGE")
        assert self._value(row, missing=True) is None
        assert self._value(row, missing=False) is None
        assert evaluate_all(q(where=[{"person": {"role": "author", "missing": True}}]).where, row).unknown_fields == {"author"}

    def test_a_chat_record_with_an_author_edge_is_still_exact(self) -> None:
        row = self._row("MESSAGE", [{"role": "AUTHORED_BY", "id": "ann", "name": "Ann"}])
        assert (self._value(row, missing=True), self._value(row, missing=False)) == (False, True)

    def test_a_mail_with_no_author_edge_is_still_a_match_for_missing(self) -> None:
        assert self._value(self._row("MAIL"), missing=True) is True

    def test_grouping_by_author_may_put_a_chat_record_with_no_edge_in_another_group(self) -> None:
        query = q(group_by={"person_role": "author"})
        assert may_be_in_another_group(query, self._row("MESSAGE")) is True
        assert may_be_in_another_group(query, self._row("MAIL")) is False

    @pytest.mark.parametrize("group_by", [{"person_role": "author"}, {"by_person": True}])
    def test_one_author_edge_does_not_say_the_chat_record_has_no_other_author(self, group_by: dict) -> None:
        # Ann linked, Bob's person write failed (or Bob is an app or of another organization): nothing stored says
        # the edges are every writer, so Bob's group may be missing the record.
        ann = [{"role": "AUTHORED_BY", "id": "ann", "name": "Ann"}]
        query = q(group_by=group_by)
        assert may_be_in_another_group(query, self._row("MESSAGE", ann)) is True
        assert may_be_in_another_group(query, self._row("MAIL", ann)) is False
        # The condition stays exact: someone wrote it.
        assert (self._value(self._row("MESSAGE", ann), missing=True),
                self._value(self._row("MESSAGE", ann), missing=False)) == (False, True)

    def test_a_chat_record_whose_mark_says_every_writer_is_linked_is_exact_by_author(self) -> None:
        ann = [{"role": "AUTHORED_BY", "id": "ann", "name": "Ann"}]
        query = q(group_by={"person_role": "author"})
        assert may_be_in_another_group(query, {**self._row("MESSAGE", ann), "authorsPartial": False}) is False
        # An app-only burst: no person of this org wrote it, so it is in no author's group, exactly.
        assert may_be_in_another_group(query, {**self._row("MESSAGE"), "authorsPartial": False}) is False
        assert may_be_in_another_group(query, {**self._row("MESSAGE", ann), "authorsPartial": True}) is True
        # Absent: stored before the mark, read as true.
        assert may_be_in_another_group(query, self._row("MESSAGE", ann)) is True

    def test_by_person_in_no_role_a_false_mark_leaves_the_other_roles_to_decide(self) -> None:
        ann = [{"role": "AUTHORED_BY", "id": "ann", "name": "Ann"}]
        query = q(group_by={"by_person": True})
        assert may_be_in_another_group(query, {**self._row("MESSAGE", ann), "authorsPartial": False}) is False
        assert may_be_in_another_group(query, {**self._row("MESSAGE", ann), "authorsPartial": True}) is True

    def test_a_false_mark_never_decides_that_nobody_wrote_a_chat_record(self) -> None:
        row = {**self._row("MESSAGE"), "authorsPartial": False}
        assert self._value(row, missing=True) is None

    def test_the_mark_is_read_only_on_chat_records(self) -> None:
        ann = [{"role": "AUTHORED_BY", "id": "ann", "name": "Ann"}]
        assert may_be_in_another_group(q(group_by={"person_role": "author"}), {**self._row("MAIL", ann), "authorsPartial": True}) is False
        assignee = [{"role": "ASSIGNED_TO", "id": "ann", "name": "Ann"}]
        assert may_be_in_another_group(q(group_by={"person_role": "assignee"}),
                                       {**self._row("MESSAGE", assignee), "authorsPartial": True}) is False

    def test_the_unassigned_lines_keep_a_chat_record_with_no_edge_apart_from_no_author(self) -> None:
        query = q(group_by={"person_role": "author"})
        lines = {g.key: (g.label, g.count) for g in unassigned(query, [self._row("MESSAGE"), self._row("MAIL")])}
        assert lines == {NO_VALUE: ("(no author)", 1), VALUE_UNKNOWN: ("unknown (author not known)", 1)}

