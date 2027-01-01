"""Who posted a chat record: ``writer_kind`` (HUMAN, APP, MIXED) and ``posting_app`` (the apps, keyed by id and labelled
by name). Absent is unknown for both; a record people alone wrote has no posting app, a miss."""

from __future__ import annotations

import pytest

from app.modules.retrieval.record_fields import FIELDS, Store
from app.modules.retrieval.record_query.evaluate import (
    NO_VALUE,
    VALUE_UNKNOWN,
    bounded_groups,
    evaluate_all,
    groups,
    unassigned,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _row(key: str, message: dict | None, *, updated: int = 1) -> dict:
    return {"_key": key, "recordName": key, "recordType": "MESSAGE", "connectorName": "SLACK WORKSPACE",
            "recordGroupId": "c", "createdAt": 1, "updatedAt": updated, "message": message, "people": [],
            "organizations": [], "links": []}


def _apps(key: str, ids: list[str] | None, names: list[str] | None, kind: str = "APP", *, updated: int = 1) -> dict:
    message = {"writerKind": kind}
    if ids is not None:
        message |= {"appIds": ids, "appNames": names}
    return _row(key, message, updated=updated)


def _wanted(field: str, *values: str) -> list:
    return q(where=[{"field": field, "in": list(values)}]).where


def test_both_are_chat_fields_of_the_message_node() -> None:
    kind, app = FIELDS["writer_kind"], FIELDS["posting_app"]
    assert (kind.store, kind.property, kind.values, kind.missing_is_unknown) == (
        Store.MESSAGE, "writerKind", ("HUMAN", "APP", "MIXED"), True)
    assert (app.store, app.property, app.multi, app.missing_is_unknown) == (Store.MESSAGE, "appIds", True, True)
    assert pushdown(q(where=[{"field": "writer_kind", "in": ["APP"]}])).get("record_types") == ["MESSAGE"]


def test_app_noise_is_left_out_with_human_and_mixed() -> None:
    rows = [_apps("a", ["A1"], ["Deploy Bot"]), _apps("m", ["A1"], ["Deploy Bot"], "MIXED"), _apps("h", [], [], "HUMAN")]
    kept = [r["_key"] for r in rows if evaluate_all(_wanted("writer_kind", "HUMAN", "MIXED"), r).value]
    assert kept == ["m", "h"]


@pytest.mark.parametrize("message", [None, {}, {"inThread": True}])
def test_a_record_saved_before_the_fields_is_not_known_for_both(message: dict | None) -> None:
    row = _row("old", message)
    assert evaluate_all(_wanted("writer_kind", "HUMAN"), row).value is None
    assert evaluate_all(_wanted("posting_app", "Deploy Bot"), row).value is None
    lines = [(g.key, g.count) for g in unassigned(q(group_by={"field": "posting_app"}), [row])]
    assert lines == [(VALUE_UNKNOWN, 1)]


def test_a_record_people_alone_wrote_has_no_posting_app() -> None:
    row = _apps("h", [], [], "HUMAN")
    assert evaluate_all(_wanted("posting_app", "Deploy Bot"), row).value is False
    assert [g.key for g in unassigned(q(group_by={"field": "posting_app"}), [row])] == [NO_VALUE]


def test_an_app_with_too_many_apps_or_none_named_keeps_its_kind_and_not_its_apps() -> None:
    row = _apps("x", None, None, "MIXED")
    assert evaluate_all(_wanted("writer_kind", "MIXED"), row).value is True
    assert evaluate_all(_wanted("posting_app", "app:A1"), row).value is None


def test_a_name_matches_the_records_stored_under_it_whatever_its_case() -> None:
    old, new = _apps("old", ["A1"], ["Deploy Bot"]), _apps("new", ["A1"], ["Release Bot"], updated=2)
    assert [evaluate_all(_wanted("posting_app", " deploy bot "), r).value for r in (old, new)] == [True, False]
    assert evaluate_all(_wanted("posting_app", "Polls"), old).value is False


def test_a_renamed_app_is_one_group_under_its_newest_name_and_its_key_matches_both() -> None:
    rows = [_apps("old", ["A1"], ["Deploy Bot"]), _apps("new", ["A1", "B2"], ["Release Bot", ""], "MIXED", updated=2)]
    shown = {g.key: (g.label, g.count) for g in groups(q(group_by={"field": "posting_app"}), rows)}
    assert shown == {"app:A1": ("Release Bot", 2), "app:B2": ("unnamed app", 1)}
    # The group's key passed back counts the app across the rename.
    assert [evaluate_all(_wanted("posting_app", "app:A1"), r).value for r in rows] == [True, True]


def test_a_group_value_selects_its_one_app_and_a_name_never_matches_a_key() -> None:
    """An app may be named like another app's key: the group value of A1 must not pick up the app named "A1"."""
    key_a1, named_a1 = _apps("k", ["A1"], ["Deploy Bot"]), _apps("n", ["A2"], ["A1"])
    assert [evaluate_all(_wanted("posting_app", "app:A1"), r).value for r in (key_a1, named_a1)] == [True, False]
    assert [evaluate_all(_wanted("posting_app", "A1"), r).value for r in (key_a1, named_a1)] == [False, True]
    any_of = q(where=[{"any_of": [{"field": "posting_app", "in": ["app:A1"]}, {"field": "writer_kind", "in": ["HUMAN"]}]}])
    assert [evaluate_all(any_of.where, r).value for r in (key_a1, named_a1)] == [True, False]


def test_the_group_cap_counts_an_app_once_across_its_names() -> None:
    rows = [_apps("old", ["A1"], ["Old"]), _apps("new", ["A1"], ["New"], updated=2)]
    capped = bounded_groups(q(group_by={"field": "posting_app"}), rows, key_cap=1)
    assert [(g.key, g.label, g.count) for g in capped.shown] == [("app:A1", "New", 2)]
    assert (capped.beyond, capped.capped) == (0, False)


def test_two_apps_with_one_name_are_two_groups() -> None:
    rows = [_apps("a", ["A1"], ["Bot"]), _apps("b", ["A2"], ["Bot"])]
    assert sorted(g.key for g in groups(q(group_by={"field": "posting_app"}), rows)) == ["app:A1", "app:A2"]


def test_groups_are_built_from_the_rows_handed_in_only() -> None:
    """The engine hands the evaluator admitted rows only, and there is no list of apps beside them: an app that posts
    only where the asker cannot read is in no group and no count."""
    readable = [_apps("a", ["A1"], ["Deploy Bot"])]
    shown = groups(q(group_by={"field": "posting_app"}), readable)
    assert [g.key for g in shown] == ["app:A1"]


@pytest.mark.parametrize("value", ["app:A1", "Deploy Bot"])
def test_a_posting_app_condition_is_decided_by_the_evaluator_not_pushed_as_a_ticket_list(value: str) -> None:
    """Every store refuses a pushed list property outside the ticket and pull request lists, so a pushed appIds failed
    the whole query; a name match is not one a store reads either."""
    from app.services.graph_db.common.record_query_rows import (
        PUSHED_LIST_PROPERTIES,
        pushed_list_property,
    )
    for query in (q(where=[{"field": "posting_app", "in": [value]}]),
                  q(where=[{"field": "posting_app", "in": [value]}, {"field": "labels", "in": ["x"]}])):
        for entry in pushdown(query).get("lists") or []:
            assert pushed_list_property(entry) in PUSHED_LIST_PROPERTIES
        assert "appIds" not in {e["property"] for e in pushdown(query).get("lists") or []}


def test_every_value_describe_shows_selects_the_records_it_described() -> None:
    """Describe showed the bare stored key, which the filter reads as a name since the group value took its own form."""
    from app.modules.retrieval.record_query.engine import _described
    rows = [_apps("k", ["A1"], ["Deploy Bot"]), _apps("n", ["A2"], ["A1"], updated=2), _apps("h", [], [], "HUMAN")]
    for name in ("posting_app", "writer_kind"):
        shown = _described(q(describe=[name]), rows)[name]
        assert shown
        for value in shown:
            hits = [r["_key"] for r in rows if evaluate_all(_wanted(name, value.key), r).value]
            assert len(hits) == value.count, (name, value.key)
    apps = {g.key: g.label for g in _described(q(describe=["posting_app"]), rows)["posting_app"]}
    assert apps == {"app:A1": "Deploy Bot", "app:A2": "A1"}
