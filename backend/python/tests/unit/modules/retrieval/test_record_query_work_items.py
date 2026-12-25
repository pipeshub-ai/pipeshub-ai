"""Tickets and projects in the record query: their fields, the names a
question uses for them, list fields that match on any value, and a state category
read from the status of a ticket stored before state categories were."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from app.models.entities import ProjectRecord, RecordType, TicketRecord
from app.modules.retrieval.record_fields import (
    FIELDS,
    LIST_FIELDS,
    Store,
    canonical_field,
    canonical_record_type,
    field,
)
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import (
    aggregate_value,
    evaluate_all,
    field_value,
    groups,
    tally,
    unassigned,
)
from app.modules.retrieval.record_query.model import RecordQuery, day_start_ms
from app.modules.retrieval.record_query.pushdown import pushdown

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
    assert [(g.label, g.count) for g in unassigned(query, rows)] == [("(no release)", 1),
                                                                     ("unknown (release not stored)", 1)]


def test_points_total_and_filter_like_any_number() -> None:
    rows = [_item("a", points=3), _item("b", points=5), _item("c")]
    query = q(where=[{"field": "points", "from": 4}], aggregate={"op": "sum", "field": "points"})
    found = tally(query, rows)
    assert [r["_key"] for r in found.matched] == ["b"] and (found.unknown, found.lacking) == ({}, {"points": 1})
    assert aggregate_value(q(aggregate={"op": "sum", "field": "points"}), rows) == (8.0, 1)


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
    assert found.unknown == {"state_category": 4}
    assert found.no_state_category == {"Ready for triage": 3}  # the file has no state category


def test_projects_have_state_categories_and_their_own_fields_and_tickets_do_not() -> None:
    project, ticket = _project("p"), _item("t")
    assert field_value(project, "state_category") == "in_progress"
    assert _verdict({"field": "health", "in": ["at_risk"]}, project) is True
    assert _verdict({"field": "progress", "to": 0.5}, project) is True
    assert _verdict({"field": "target_date", "from": "2026-06-01", "to": "2026-06-30"}, project) is True
    assert _verdict({"field": "project_status", "in": ["started"]}, project) is True
    # A field of another record type is a miss; a list written only by newer writers stays unknown.
    assert _verdict({"field": "health", "in": ["AT_RISK"]}, ticket) is False
    assert _verdict({"field": "release", "in": ["2.0"]}, project) is None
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
