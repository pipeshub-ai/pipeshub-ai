"""Tickets and projects in the record query: their fields, the names a
question uses for them, list fields that match on any value, and a state category
read from the status of a ticket stored before state categories were."""

from __future__ import annotations

import random
from collections import Counter
from typing import Any

import pytest
from pydantic import ValidationError

from app.models.entities import ProjectRecord, RecordType, TicketRecord
from app.modules.retrieval.record_fields import (
    FIELDS,
    LIST_FIELDS,
    ROLE_EDGES,
    ROLE_OF_EDGE,
    FieldKind,
    Store,
    canonical_field,
    canonical_record_type,
    field,
)
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import (
    NOT_KEPT,
    VALUE_UNKNOWN,
    WITHOUT_VALUE,
    aggregate_value,
    evaluate_all,
    field_value,
    groups,
    may_be_in_another_group,
    other_group,
    settle,
    tally,
    unassigned,
)
from app.modules.retrieval.record_query.model import RecordQuery, day_start_ms
from app.modules.retrieval.record_query.pushdown import pushdown
from app.modules.retrieval.record_types import (
    WORK_ITEM_TYPES,
    WORK_TYPES,
    family_of,
)

MAR_1 = day_start_ms("2026-03-01")


def _item(key: str, *, status: str | None = "IN_PROGRESS", source_status: str | None = "In Progress",
          category: str | None = "in_progress", legacy: bool = False, item_type: str | None = "FEATURE",
          releases: list[str] | None = None, labels: list[str] | None = None, points: float | None = None,
          connector: str = "JIRA") -> dict[str, Any]:
    ticket: dict[str, Any] = {
        "status": status, "sourceStatus": source_status, "priority": "HIGH", "type": item_type,
        "labels": labels if labels is not None else [], "milestone": None,
        "fixVersions": releases if releases is not None else [], "components": [], "iterations": [],
        "storyPoints": points, "stateCategory": category,
    }
    if legacy:
        # Synced before state categories and list fields were stored: the properties are absent.
        for key_ in ("stateCategory", "fixVersions", "components", "iterations", "storyPoints"):
            ticket[key_] = None
    return {
        "_key": key, "recordName": key, "recordType": "TICKET", "connectorName": connector,
        "createdAt": MAR_1, "updatedAt": MAR_1, "ticket": ticket, "project": None,
        "people": [], "organizations": [], "links": [],
    }


def _project(key: str, *, health: str | None = "AT_RISK", progress: float | None = 0.4,
             category: str | None = "in_progress", status: str | None = "Started") -> dict[str, Any]:
    return {
        "_key": key, "recordName": key, "recordType": "PROJECT", "connectorName": "LINEAR",
        "createdAt": MAR_1, "updatedAt": MAR_1, "ticket": None,
        "project": {"status": status, "health": health, "progress": progress, "stateCategory": category,
                    "targetAt": day_start_ms("2026-06-30"), "startAt": MAR_1, "completedAt": None,
                    "leadName": "Lee", "priority": None},
        "people": [], "organizations": [], "links": [],
    }


def _file(key: str) -> dict[str, Any]:
    return {"_key": key, "recordName": key, "recordType": "FILE", "connectorName": "JIRA", "createdAt": MAR_1,
            "updatedAt": MAR_1, "ticket": None, "project": None, "people": [], "organizations": [], "links": []}


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(q(where=[cond]).where, row).value


# -- the registry


def test_work_item_and_project_fields_are_declared_with_what_they_read() -> None:
    assert field("state_category").values == ("not_started", "in_progress", "open", "done", "cancelled")
    assert field("state_category").record_types == frozenset(
        {"TICKET", "CASE", "PROJECT", "RELEASE", "ITERATION", "PULL_REQUEST"},
    )
    assert field("release").property == "fixVersions" and field("points").property == "storyPoints"
    assert set(LIST_FIELDS) == {"labels", "component", "release", "iteration"}
    for name in ("health", "progress", "start_date", "target_date", "completed", "project_status"):
        assert FIELDS[name].record_types == frozenset({"PROJECT", "RELEASE", "ITERATION"}), name
    for name in ("item_type", "labels", "component", "release", "iteration", "milestone", "points"):
        assert "PROJECT" not in (FIELDS[name].record_types or ()), name
    assert all(f.description for f in FIELDS.values() if f.store in (Store.PROJECT, Store.WORK))


def _written(record: Any) -> set[str]:  # noqa: ANN401
    return set(record.to_arango_record())


def test_every_project_field_is_a_property_the_project_model_writes() -> None:
    written = _written(ProjectRecord(
        org_id="o", record_name="p", record_type=RecordType.PROJECT, external_record_id="x",
        version=1, origin="CONNECTOR", connector_name="LINEAR", connector_id="c",
    ))
    ticket = _written(TicketRecord(
        org_id="o", record_name="t", record_type=RecordType.TICKET, external_record_id="x",
        version=1, origin="CONNECTOR", connector_name="JIRA", connector_id="c",
    ))
    assert {f.property for f in FIELDS.values() if f.store is Store.PROJECT} <= written
    assert {f.property for f in FIELDS.values() if f.store is Store.WORK} <= written & ticket


def test_other_names_of_fields_and_record_types_fold_to_the_declared_ones() -> None:
    assert canonical_field("Sprint") == "iteration" and canonical_field("fix_version") == "release"
    assert canonical_field("issue_type") == "item_type"
    for alias in ("issue", "Issue", "ticket"):
        assert canonical_record_type(alias) == "TICKET"
    assert canonical_record_type("story") == "STORY"  # an item_type, never a record type
    with pytest.raises(ValueError, match="fields: amount"):
        canonical_field("colour")


def test_story_points_is_a_source_field_name_and_not_another_name_of_points() -> None:
    # points is the normalised estimate and may come from another estimate field, so a question about the source's
    # own story point field must not land on it; the name is looked up as an attribute instead.
    with pytest.raises(ValueError, match="unknown field 'story_points'"):
        canonical_field("story_points")
    query = q(describe=["story_points"])
    assert query.describe == ["story_points"] and query.attribute_lookups == ["story_points"]
    with pytest.raises(ValidationError, match="unknown field 'story_points'"):
        q(aggregate={"op": "sum", "field": "story_points"})


def test_points_is_described_as_the_normalised_estimate_that_may_combine_fields() -> None:
    description = FIELDS["points"].description
    assert "the story points the source stores" not in description
    assert "normalised estimate" in description and "combine" in description


def test_a_query_reads_aliases_as_stored_and_pushes_the_record_type_down() -> None:
    query = q(where=[{"field": "record_type", "in": ["ticket", "issue"]},
                     {"field": "state_category", "in": ["Not started", "in-progress"]},
                     {"field": "sprint", "in": ["S1"]}],
              aggregate={"op": "sum", "field": "points"}, group_by={"field": "fix_versions"},
              describe=["state_category"], sort="target_date desc")
    assert [c.field for c in query.where] == ["record_type", "state_category", "iteration"]
    assert query.where[0].in_ == ["TICKET", "TICKET"]
    assert query.where[1].in_ == ["not_started", "in_progress"]
    assert query.aggregate.field == "points" and query.group_by.field == "release"
    assert query.describe == ["state_category"] and query.sort == "target_date desc"
    assert pushdown(query) == {"record_types": ["TICKET"], "state_categories": [["not_started", "in_progress"]],
                               "lists": [{"property": "iterations", "values": ["S1"]}]}


def test_a_state_category_takes_only_declared_values() -> None:
    with pytest.raises(ValidationError, match="values: not_started"):
        q(where=[{"field": "state_category", "in": ["blocked"]}])


# -- list fields


def test_a_list_field_matches_when_any_value_is_wanted_case_insensitively() -> None:
    row = _item("a", releases=["2.0", "2.1"], labels=["Checkout"])
    assert _verdict({"field": "release", "in": ["2.1"]}, row) is True
    assert _verdict({"field": "labels", "in": ["checkout", "x"]}, row) is True
    assert _verdict({"field": "release", "in": ["3.0"]}, row) is False
    # Carrying none is a miss; not stored at all (synced before) is unknown.
    assert _verdict({"field": "release", "in": ["2.0"]}, _item("b")) is False
    assert _verdict({"field": "release", "in": ["2.0"]}, _item("c", legacy=True)) is None
    assert _verdict({"not": {"field": "release", "in": ["2.0"]}}, _item("b")) is True


def test_grouping_by_a_list_field_counts_a_record_under_each_value_and_lists_the_rest() -> None:
    rows = [_item("a", releases=["2.0", "2.1"]), _item("b", releases=["2.0"]), _item("c"), _item("d", legacy=True),
            _file("f")]
    query = q(group_by={"field": "release"})
    assert [(g.key, g.count) for g in groups(query, rows)] == [("2.0", 2), ("2.1", 1)]
    # We keep no release of a file, which is not to say that it has none.
    assert [(g.label, g.count) for g in unassigned(query, rows)] == [
        ("(no release)", 1), ("(no release kept)", 1), ("unknown (release not stored)", 1)]


def test_points_total_and_filter_like_any_number() -> None:
    rows = [_item("a", points=3), _item("b", points=5), _item("c")]
    query = q(where=[{"field": "points", "from": 4}], aggregate={"op": "sum", "field": "points"})
    found = tally(query, rows)
    assert [r["_key"] for r in found.matched] == ["b"] and (found.unknown, found.lacking) == ({}, {"points": 1})
    assert aggregate_value(q(aggregate={"op": "sum", "field": "points"}), rows) == (8.0, 1, 0)


# -- state categories


def test_a_ticket_stored_without_a_state_category_takes_one_from_its_status() -> None:
    legacy = _item("old", status="CLOSED", source_status="Closed", legacy=True)
    assert field_value(legacy, "state_category") == "done"
    assert _verdict({"field": "state_category", "in": ["done"]}, legacy) is True
    # A source's own category wins over its status.
    wont = _item("w", status="CLOSED", source_status="Won't do", category="cancelled")
    assert field_value(wont, "state_category") == "cancelled"


def test_a_status_that_maps_to_no_state_category_is_unknown_and_counted_by_its_raw_name() -> None:
    triage = [_item(f"t{i}", status="UNKNOWN", source_status="Ready for triage", legacy=True) for i in range(3)]
    rows = [*triage, _item("done", status="DONE", source_status="Done", category="done"), _file("f")]
    found = tally(q(where=[{"field": "state_category", "in": ["done"]}]), rows)
    assert [r["_key"] for r in found.matched] == ["done"]
    assert (found.unknown, found.unjudged) == ({"state_category": 3}, 3)
    assert found.no_state_category == {"Ready for triage": 3} and found.never_carried == {"state_category": 1}  # the file


def test_projects_have_state_categories_and_their_own_fields_and_tickets_do_not() -> None:
    project, ticket = _project("p"), _item("t")
    assert field_value(project, "state_category") == "in_progress"
    assert _verdict({"field": "health", "in": ["at_risk"]}, project) is True
    assert _verdict({"field": "progress", "to": 0.5}, project) is True
    assert _verdict({"field": "target_date", "from": "2026-06-01", "to": "2026-06-30"}, project) is True
    assert _verdict({"field": "project_status", "in": ["started"]}, project) is True
    # A field of another record type is a miss; a list we do not keep for a project puts it outside, with and without a negation.
    assert _verdict({"field": "health", "in": ["AT_RISK"]}, ticket) is False
    for release in ({"field": "release", "in": ["2.0"]}, {"not": {"field": "release", "in": ["2.0"]}}):
        found = tally(q(where=[release]), [project])
        assert (found.matched, found.unknown, found.never_carried) == ([], {}, {"release": 1})
    assert _verdict({"field": "status", "in": ["OPEN"]}, project) is False
    # A project's status names no state category: without its own, it has none.
    assert field_value(_project("q", category=None, status="DONE"), "state_category") is None


def test_grouping_by_state_category_lists_uncategorised_work_items_by_raw_status() -> None:
    rows = [_item("a"), _item("b", status="DONE", source_status="Done", category="done"),
            _item("c", status="UNKNOWN", source_status="Parked", legacy=True),
            _item("d", status=None, source_status=None, legacy=True), _project("p")]
    query = q(group_by={"field": "state_category"})
    assert [(g.key, g.count) for g in groups(query, rows)] == [("in_progress", 2), ("done", 1)]
    assert [(g.label, g.count) for g in unassigned(query, rows)] == [
        ("no state category: status '(no status)'", 1), ("no state category: status 'Parked'", 1),
    ]


def test_describe_counts_state_categories_and_list_values_and_names_uncategorised_ones() -> None:
    rows = [_item("a", releases=["2.0", "2.1"]), _item("b", releases=["2.0"]),
            _item("c", status="UNKNOWN", source_status="Parked", legacy=True)]
    result = engine._result(q(describe=["state_category", "release"]), rows, approximate=False, app_names={})
    assert [(g.key, g.count) for g in result.described["state_category"]] == [("in_progress", 2)]
    assert [(g.key, g.count) for g in result.described["release"]] == [("2.0", 2), ("2.1", 1)]
    assert result.no_state_category == {"Parked": 1} and result.no_state_category_unjudged == 0
    filtered = engine._result(q(where=[{"field": "state_category", "in": ["done"]}]), rows, approximate=False)
    assert filtered.no_state_category == {"Parked": 1} and filtered.no_state_category_unjudged == 1


def test_a_row_shows_its_state_category_with_the_source_status_when_they_differ() -> None:
    wont_row = {**_item("w", status="CLOSED", source_status="Won't do", category="done"), "connectorId": "app-j"}
    # The app as the user named it, else the connector, never re-cased.
    assert engine.row_view(wont_row, {"app-j": "Jira Cloud"})["state_category"] == "done (Jira Cloud: Won't do)"
    assert engine.row_view(wont_row, {"other": "x"})["state_category"] == "done (JIRA: Won't do)"
    snow = {**_item("s", status="CLOSED", source_status="Closed Skipped", category="done", connector="SERVICENOW")}
    assert engine.row_view(snow)["state_category"] == "done (SERVICENOW: Closed Skipped)"
    assert engine.row_view(_item("a"))["state_category"] == "in_progress"
    assert engine.row_view(_item("u", status="UNKNOWN", source_status="Parked", legacy=True))["state_category"] == "not mapped"
    assert "state_category" not in engine.row_view(_file("f"))
    view = engine.row_view({**_item("r", releases=["2.0"], points=3)})
    assert view["releases"] == ["2.0"] and view["points"] == 3 and view["item_type"] == "FEATURE"
    project = engine.row_view(_project("p"))
    assert project["state_category"] == "in_progress (LINEAR: Started)" and project["health"] == "AT_RISK"
    assert project["progress"] == "40%" and project["target_date"] == "2026-06-30" and project["lead"] == "Lee"


# -- pushdown


def test_a_state_category_or_list_in_is_pushed_down_as_a_prune_of_known_misses() -> None:
    pushed = pushdown(q(where=[{"field": "state_category", "in": ["Done", "cancelled"]},
                               {"field": "release", "in": ["2.0", "v2.1"]}, {"field": "sprint", "in": ["s1"]}]))
    assert pushed["state_categories"] == [["done", "cancelled"]]
    assert pushed["lists"] == [{"property": "fixVersions", "values": ["2.0", "V2.1"]},
                               {"property": "iterations", "values": ["S1"]}]


def test_a_negated_or_alternative_state_category_is_left_to_the_evaluator() -> None:
    for where in ([{"not": {"field": "state_category", "in": ["done"]}}],
                  [{"any_of": [{"field": "state_category", "in": ["done"]}, {"field": "labels", "in": ["x"]}]}],
                  [{"not": {"field": "labels", "in": ["x"]}}]):
        pushed = pushdown(q(where=where))
        assert "state_categories" not in pushed and "lists" not in pushed, where


def _pull(key: str, *, status: str | None, category: str | None) -> dict[str, Any]:
    return {**_file(key), "recordType": "PULL_REQUEST", "pullRequest": {"status": status, "stateCategory": category}}


def test_a_pull_request_is_a_work_item_with_a_state_category() -> None:
    assert "PULL_REQUEST" in FIELDS["state_category"].record_types
    merged = _pull("m", status="DONE", category="done")
    assert field_value(merged, "state_category") == "done"
    assert _verdict({"field": "state_category", "in": ["done"]}, merged) is True
    # Stored before state categories were: read from the normalised status as the model reads it.
    assert field_value(_pull("o", status="CANCELLED", category=None), "state_category") == "cancelled"
    # GitLab's own word "closed" (dropped unmerged) is no normalised status: not mapped.
    gitlab = _pull("g", status="closed", category=None)
    assert field_value(gitlab, "state_category") is None
    found = tally(q(where=[{"field": "state_category", "in": ["done"]}]), [merged, gitlab])
    assert [r["_key"] for r in found.matched] == ["m"] and found.no_state_category == {"closed": 1}


# -- every match is told: the groups, the other records and those in no group add up


@pytest.mark.parametrize("name", [*LIST_FIELDS, "state_category"])
def test_a_match_that_is_no_ticket_is_told_as_a_record_without_the_value(name: str) -> None:
    unwritten = {**_item("not written yet"), "ticket": None}
    rows = [_file("file"), {**_file("page"), "recordType": "CONFLUENCE_PAGE"}, {**_file("table"), "recordType": "SQL_TABLE"}, unwritten]
    told = [(g.label, g.count) for g in unassigned(q(group_by={"field": name}), rows)]
    # Only the ticket whose own fields are not written may have a value here.
    assert told == [(f"(no {name} kept)", 3), (f"unknown ({name} not stored)", 1)]


@pytest.mark.parametrize(("name", "kind"), [("labels", "MAIL"), ("state_category", "DEAL"),
                                           ("state_category", "COMMENT"), ("release", None)])
def test_a_value_stored_and_not_read_is_not_said_to_be_not_stored(name: str, kind: str | None) -> None:
    other = {**_file("other"), "recordType": kind}
    unwritten = {**_item("not written yet"), "ticket": None}
    assert _told(name, unwritten) == [(f"unknown ({name} not stored)", 1)]
    for rows in ([other], [unwritten, other]):
        assert _told(name, *rows) == [(f"unknown ({name} not stored or not read)", len(rows))]


def test_a_grouping_by_state_category_tells_a_status_of_none_apart_from_a_file() -> None:
    rows = [_item("a"), _item("b", status="UNKNOWN", source_status="Parked", legacy=True), _file("f"), _file("g")]
    assert [(g.label, g.count) for g in unassigned(q(group_by={"field": "state_category"}), rows)] == [
        ("no state category: status 'Parked'", 1), ("(no state_category kept)", 2),
    ]


# Every type a record can have, one the product does not know and none, and the node its connector writes for it: written
# down here, so a type the registry leaves out (TASK) is in the generated records all the same.
_TYPES = [*(t.value for t in RecordType), "A_NEW_TYPE", None]
_NODES = {RecordType.TICKET: "ticket", RecordType.CASE: "ticket", RecordType.TASK: "ticket", RecordType.PROJECT: "project",
          RecordType.RELEASE: "project", RecordType.ITERATION: "project", RecordType.DEAL: "deal", RecordType.PULL_REQUEST: "pullRequest"}
# Types whose connectors store something like the field that the query does not read, and those that say nothing.
_NOT_READ = {"labels": {"MAIL", "GROUP_MAIL"}, "state_category": {"DEAL", "COMMENT", "INLINE_COMMENT"}}
_NOT_SAID = {"OTHERS", "A_NEW_TYPE", None}
_SINGLE = [{"field": f.name} for f in FIELDS.values()
           if (f.kind in (FieldKind.VALUE, FieldKind.TEXT) or f.store is Store.PARENT) and not f.multi]
_MONTHS = [{"month": f.name} for f in FIELDS.values() if f.kind is FieldKind.DATE]
_SEVERAL = [*({"field": name} for name in LIST_FIELDS), *({"person_role": r} for r in ROLE_EDGES), {"by_person": True},
            {"organization": True}]


def _any_row(rng: random.Random, i: int) -> dict[str, Any]:
    """A record of any type: its type's node written or not, and any of its values there, empty or never stored."""
    record_type = rng.choice(_TYPES)

    def value(*values: object) -> object:
        return rng.choice([None, *values])

    def several(prefix: str) -> object:
        return value([], [f"{prefix}{rng.randrange(6)}"], [f"{prefix}{n}" for n in rng.sample(range(6), 2)])

    day = 86_400_000
    nodes: dict[str, dict[str, Any]] = {
        "ticket": {"status": value("OPEN", "DONE", "UNKNOWN"), "sourceStatus": value("Open", "Parked"), "priority": value("HIGH"),
                   "type": value("BUG", "STORY"), "stateCategory": value("done", "open"), "milestone": value("M1", ""),
                   "labels": several("l"), "components": several("c"), "fixVersions": several("v"), "iterations": several("i"),
                   "resolvedAt": value(MAR_1), "dueAt": value(MAR_1 + 40 * day)},
        "project": {"status": value("Started"), "stateCategory": value("done"), "health": value("AT_RISK"),
                    "startAt": value(MAR_1), "targetAt": value(MAR_1), "completedAt": value(MAR_1)},
        "deal": {"closeDate": value("2026-01-15"), "isWon": value(True, False), "isClosed": value(True, False)},
        "pullRequest": {"status": value("merged", "odd"), "stateCategory": value("done"), "labels": several("l"),
                        "milestone": value("M1", ""), "closedAt": value(MAR_1), "mergedAt": value(MAR_1)},
    }
    row: dict[str, Any] = {
        "_key": f"r{i}", "recordType": record_type, "connectorName": rng.choice(["JIRA", "DRIVE"]),
        "createdAt": value(MAR_1 - rng.randrange(900) * day), "updatedAt": MAR_1, "parent": value("p1", "p2"),
        "extractionStatus": rng.choice(["COMPLETED", "FAILED", "NOT_STARTED"]), "contentState": value("current", "archived"),
        **dict.fromkeys(nodes),
        "people": [{"role": rng.choice(list(ROLE_OF_EDGE)), "id": f"u{n}", "name": f"U{n}"} for n in rng.sample(range(5), rng.randint(0, 2))],
        "organizations": [{"id": f"o{n}", "name": f"O{n}"} for n in rng.sample(range(4), rng.randint(0, 2))], "links": [],
    }
    node = _NODES.get(record_type)
    if node is not None and rng.random() < 0.8:
        row[node] = nodes[node]
    return row


def _not_known(row: dict[str, Any], name: str) -> bool:
    """A record nothing says the value of ``name`` for: its type carries it and its node is not written or holds none, or
    what is stored is not read, or nothing says what the record is."""
    if row["recordType"] in _NOT_SAID or row["recordType"] in _NOT_READ.get(name, ()):
        return True
    node = _NODES.get(row["recordType"])
    if name == "state_category":
        return node in ("ticket", "project", "pullRequest") and (row[node] is None or field_value(row, name) is None)
    if node == "pullRequest" and FIELDS[name].pull_requests:
        return row[node] is None or row[node][FIELDS[name].property] is None
    return node == "ticket" and (row[node] is None or row[node][FIELDS[name].property] is None)


def _has_one(row: dict[str, Any], grouping: dict[str, Any]) -> bool:
    if "field" in grouping:
        return bool(field_value(row, grouping["field"]))
    if "organization" in grouping:
        return bool(row["organizations"])
    edges = ROLE_EDGES[grouping["person_role"]] if "person_role" in grouping else tuple(ROLE_OF_EDGE)
    return any(p["role"] in edges for p in row["people"])


@pytest.mark.parametrize("seed", range(60))
def test_every_grouping_of_records_of_all_types_tells_each_match(seed: int) -> None:
    rng = random.Random(seed)
    rows = [_any_row(rng, i) for i in range(rng.randint(0, 60))]
    for grouping in [*_SINGLE, *_MONTHS, *_SEVERAL]:
        query = q(group_by=grouping, top=rng.choice([1, 3, 20]))
        result = engine._result(query, rows, approximate=False, app_names={})
        shown, apart = sum(g.count for g in result.groups), sum(g.count for g in result.unassigned)
        if grouping in _SEVERAL:
            # A record with two values is in two groups: those in at least one, and those in none.
            assert apart == sum(not _has_one(r, grouping) for r in rows), grouping
        else:
            rest = other_group(query, rows, result.groups)
            assert shown + (rest.count if rest else 0) + apart == result.total == len(rows), grouping
        if grouping.get("field") in (*LIST_FIELDS, "state_category"):
            # Said to be unknown exactly where the number of other groups is a lower bound for it.
            not_known = sum(g.count for g in result.unassigned if g.label.startswith(("unknown", "no state category")))
            assert not_known == sum(_not_known(r, grouping["field"]) for r in rows), grouping
            assert not_known == sum(may_be_in_another_group(query, r) for r in rows), grouping


def _told(name: str, *rows: dict[str, Any]) -> list[tuple[str, int]]:
    return [(g.label, g.count) for g in unassigned(q(group_by={"field": name}), list(rows))]


@pytest.mark.parametrize("name", LIST_FIELDS)
def test_a_task_stored_before_the_field_was_is_unknown_as_a_ticket_is(name: str) -> None:
    # Salesforce stores a task as a ticket of record type TASK.
    task = {**_item("task"), "recordType": "TASK", "ticket": {"status": "OPEN"}}
    assert _told(name, task) == [(f"unknown ({name} not stored)", 1)]
    result = engine._result(q(group_by={"field": name}), [task], approximate=False, app_names={})
    assert (result.other_groups, result.other_groups_at_least) == (0, True)


@pytest.mark.parametrize("name", [*LIST_FIELDS, "state_category"])
def test_a_task_whose_ticket_is_not_written_yet_is_unknown(name: str) -> None:
    task = {**_item("task"), "recordType": "TASK", "ticket": None}
    assert _told(name, task) == [(f"unknown ({name} not stored)", 1)]
    result = engine._result(q(group_by={"field": name}), [task], approximate=False, app_names={})
    assert (result.other_groups, result.other_groups_at_least) == (0, True)


def test_a_task_is_no_member_of_the_work_family() -> None:
    assert family_of("TASK") is None
    assert "TASK" not in WORK_ITEM_TYPES | WORK_TYPES


def test_the_lines_of_matches_in_no_group_have_keys_and_sums_of_their_own() -> None:
    none, unread = _item("none", labels=[], points=2), _item("unread", points=3)
    unread["ticket"]["labels"] = None
    lines = unassigned(q(group_by={"field": "labels"}, aggregate={"op": "sum", "field": "points"}), [none, unread])
    assert [g.value for g in lines] == [2, 3]
    assert len({g.key for g in lines}) == 2


def test_a_ticket_labelled_as_a_line_without_a_value_is_keyed_apart_from_it() -> None:
    legacy = _item("legacy", legacy=True)
    legacy["ticket"]["labels"] = None
    query = q(group_by={"field": "labels"})
    apart = [g.key for g in unassigned(query, [_item("a"), legacy])]
    rows = [_item("a"), legacy, _item("b", labels=["none", "unknown", *apart])]
    shown, lines = groups(query, rows), unassigned(query, rows)
    assert sorted(g.label for g in shown) == sorted(["none", "unknown", *apart])
    assert [(g.label, g.count) for g in lines] == [("(no labels)", 1), ("unknown (labels not stored)", 1)]
    assert len({g.key for g in [*shown, *lines]}) == 6
    # The key of any value a source stores is the value, which a condition takes.
    assert {"none", "unknown"} <= {g.key for g in shown}


def test_the_keys_of_the_lines_without_a_value_stay_apart_when_trimmed() -> None:
    legacy = _item("legacy", legacy=True)
    legacy["ticket"]["labels"] = None
    query = q(group_by={"field": "labels"})
    apart = (WITHOUT_VALUE, NOT_KEPT, VALUE_UNKNOWN)
    labels = ["none", " none", "unknown ", *(blank + key for blank in ("", " ") for key in apart)]
    rows = [_item("a"), legacy, _file("f"), *(_item(f"r{i}", labels=[label]) for i, label in enumerate(labels))]
    assert [g.key for g in unassigned(query, rows)] == list(apart)
    assert [k.strip() for k in apart] == list(apart)
    # Every key a label gets, as it is and trimmed, is none of the three.
    keys = [g.key for g in groups(query, rows)]
    assert len(set(keys)) == len(labels)
    assert not {k.strip() for k in keys} & set(apart)


def test_only_matches_are_told_as_without_a_value() -> None:
    query = q(where=[{"field": "record_type", "in": ["TICKET"]}], group_by={"field": "labels"})
    result = engine._result(query, [_item("a", labels=["x"]), _file("f")], approximate=False, app_names={})
    assert (result.total, result.unassigned) == (1, [])


# -- how many records no condition could judge


def test_a_record_is_counted_once_however_many_conditions_could_not_judge_it() -> None:
    legacy, other = _item("a", legacy=True), _item("b", releases=["1"], labels=["x"])
    one = {"field": "release", "in": ["2.0"]}
    two = {"field": "iteration", "in": ["S1"]}

    def said(where: list[dict[str, Any]], rows: list[dict[str, Any]]) -> tuple[dict[str, int], int]:
        result = engine._result(q(where=where), rows, approximate=False, app_names={})
        return result.unknown, result.unjudged

    assert said([one], [legacy, other]) == ({"release": 1}, 1)
    assert said([{"any_of": [one, two]}], [legacy, other]) == ({"release": 1, "iteration": 1}, 1)
    assert said([one, two], [legacy, _item("c", legacy=True), _file("f")]) == ({"release": 2, "iteration": 2}, 2)
    # Judged by one condition is judged; without a condition there is nothing to judge.
    assert said([one, {"field": "labels", "in": ["x"]}], [legacy, other]) == ({}, 0)
    assert said([], [legacy, other]) == ({}, 0)


def test_the_number_of_unjudged_records_lies_between_the_largest_reason_and_their_sum() -> None:
    rng = random.Random(5)
    seen: Counter[bool] = Counter()
    for _ in range(200):
        rows = [_any_row(rng, i) for i in range(rng.randint(1, 4))]
        where = [{"any_of": [{"field": f, "in": ["done" if f == "state_category" else "x1"]} for f in
                             rng.sample(["labels", "release", "state_category", "component"], 2)]}]
        query = q(where=where)
        result = engine._result(query, rows, approximate=False, app_names={})
        assert result.unjudged == sum(settle(query.where, r).value is None for r in rows)
        assert max(result.unknown.values(), default=0) <= result.unjudged <= sum(result.unknown.values())
        seen[result.unjudged < sum(result.unknown.values())] += 1
    assert seen[True] and seen[False]


def _judged(where: list[dict[str, Any]], rows: list[dict[str, Any]], *, approximate: bool = False) -> tuple[int, int, dict[str, int]]:
    result = engine._result(q(where=where), rows, approximate=approximate, app_names={})
    return result.total, result.unjudged, result.unknown


def test_records_not_judged_for_different_reasons_are_all_counted() -> None:
    first, second = _item("first"), _item("second")
    first["ticket"]["labels"] = second["ticket"]["fixVersions"] = None
    where = [{"any_of": [{"field": "labels", "in": ["x"]}, {"field": "release", "in": ["1"]}]}]
    assert _judged(where, [first, second]) == (0, 2, {"labels": 1, "release": 1})
    many = [{**first, "_key": f"r{i}"} for i in range(60)]
    for approximate in (False, True):
        assert _judged(where, many, approximate=approximate)[1] == 60


def test_a_record_not_classified_or_with_nobody_known_in_a_role_is_not_judged() -> None:
    row = {**_item("a"), "extractionStatus": None}
    assert _judged([{"organization": {"ids": ["o"]}}], [row])[:2] == (0, 1)
    assert _judged([{"person": {"role": "assignee", "missing": True}}], [row])[:2] == (0, 1)


def test_a_record_ruled_out_does_not_make_the_number_of_groups_a_lower_bound() -> None:
    known, ruled_out = _item("known", labels=["x"]), _item("ruled out")
    ruled_out["ticket"].update(priority="LOW", labels=None)
    query = q(where=[{"field": "priority", "in": ["HIGH"]}], group_by={"field": "labels"})
    result = engine._result(query, [known, ruled_out], approximate=False, app_names={})
    assert (result.total, result.unjudged, result.other_groups, result.other_groups_at_least) == (1, 0, 0, False)
