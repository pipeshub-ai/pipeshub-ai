"""A value an older build of a connector stored for "the source has none" reads as not known, never as that value and
never as none (``record_fields.OLDER_NO_VALUE_FORMS``). Zendesk stored ``UNKNOWN`` for a ticket without a priority; it
now stores no value, so a Zendesk ticket still holding ``UNKNOWN`` is unknown until it is read again."""

from __future__ import annotations

from typing import Any

import pytest

from app.modules.retrieval.record_fields import (
    OLDER_NO_VALUE_FORMS,
    older_no_value_form,
)
from app.modules.retrieval.record_query.engine import row_view
from app.modules.retrieval.record_query.evaluate import (
    NO_VALUE,
    VALUE_UNKNOWN,
    evaluate_all,
    field_value,
    may_be_in_another_group,
    tally,
    without_group,
)
from app.modules.retrieval.record_query.model import RecordQuery, day_start_ms

MAR_1 = day_start_ms("2026-03-01")


def _ticket(key: str, priority: str | None, *, connector: str = "ZENDESK") -> dict[str, Any]:
    return {
        "_key": key, "recordName": key, "recordType": "TICKET", "connectorName": connector,
        "createdAt": MAR_1, "updatedAt": MAR_1, "project": None, "people": [], "organizations": [], "links": [],
        "ticket": {"status": "OPEN", "sourceStatus": "open", "priority": priority, "type": "QUESTION",
                   "labels": [], "stateCategory": "todo"},
    }


def _article(key: str, *, connector: str = "ZENDESK") -> dict[str, Any]:
    return {"_key": key, "recordName": key, "recordType": "WEBPAGE", "connectorName": connector, "createdAt": MAR_1,
            "updatedAt": MAR_1, "ticket": None, "project": None, "people": [], "organizations": [], "links": []}


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(q(where=[cond]).where, row).value


MISSING = {"field": "priority", "missing": True}
PRESENT = {"field": "priority", "missing": False}
LOW = {"field": "priority", "in": ["LOW"]}
UNKNOWN = {"field": "priority", "in": ["UNKNOWN"]}


def test_the_table_names_zendesk_priority_unknown() -> None:
    assert OLDER_NO_VALUE_FORMS == {"priority": {"ZENDESK": frozenset({"UNKNOWN"})}}
    assert older_no_value_form("priority", "ZENDESK", "UNKNOWN")
    assert not older_no_value_form("priority", "JIRA", "UNKNOWN")
    assert not older_no_value_form("priority", "ZENDESK", "LOW")
    assert not older_no_value_form("status", "ZENDESK", "UNKNOWN")


@pytest.mark.parametrize("cond", [MISSING, PRESENT, LOW, UNKNOWN, {"not": UNKNOWN}, {"not": MISSING}],
                         ids=["missing", "present", "in_low", "in_unknown", "not_in_unknown", "not_missing"])
def test_a_zendesk_ticket_stored_with_unknown_is_not_known(cond: dict[str, Any]) -> None:
    row = _ticket("z-old", "UNKNOWN")
    assert field_value(row, "priority") is None
    assert _verdict(cond, row) is None


def test_a_zendesk_ticket_with_no_priority_stored_as_none_is_missing() -> None:
    row = _ticket("z-new", None)
    assert _verdict(MISSING, row) is True
    assert _verdict(PRESENT, row) is False
    assert _verdict(LOW, row) is False
    assert _verdict(UNKNOWN, row) is False


def test_a_zendesk_ticket_with_a_priority_reads_as_before() -> None:
    row = _ticket("z-low", "LOW")
    assert _verdict(LOW, row) is True
    assert _verdict(MISSING, row) is False
    assert _verdict(UNKNOWN, row) is False


def test_another_connectors_unknown_stays_a_value() -> None:
    """UNKNOWN keeps its one meaning elsewhere: the source has a priority that could not be mapped."""
    row = _ticket("j-1", "UNKNOWN", connector="JIRA")
    assert field_value(row, "priority") == "UNKNOWN"
    assert _verdict(UNKNOWN, row) is True
    assert _verdict(MISSING, row) is False
    assert _verdict(LOW, row) is False


@pytest.mark.parametrize("cond", [MISSING, LOW], ids=["missing", "in_low"])
def test_a_zendesk_record_of_another_type_reads_as_another_sources(cond: dict[str, Any]) -> None:
    assert _verdict(cond, _article("z-article")) == _verdict(cond, _article("j-article", connector="JIRA"))


def test_a_count_of_missing_priority_tells_the_older_tickets_as_unknown() -> None:
    rows = [_ticket("old-1", "UNKNOWN"), _ticket("old-2", "UNKNOWN"), _ticket("new", None), _ticket("low", "LOW")]
    found = tally(q(where=[MISSING]), rows)
    assert [r["_key"] for r in found.matched] == ["new"]
    assert found.unknown["priority"] == 2
    assert found.unjudged == 2


def test_grouping_by_priority_puts_the_older_tickets_under_not_known() -> None:
    rows = [_ticket("old", "UNKNOWN"), _ticket("new", None), _ticket("jira", "UNKNOWN", connector="JIRA")]
    query = q(group_by={"field": "priority"})
    told = without_group(query, rows)
    assert [r["_key"] for r in told[VALUE_UNKNOWN]] == ["old"]
    assert [r["_key"] for r in told[NO_VALUE]] == ["new"]
    assert may_be_in_another_group(query, rows[0]) is True
    assert may_be_in_another_group(query, rows[1]) is False


def test_a_listed_row_never_shows_the_older_form() -> None:
    """A row and its citation say what the query read: no priority for the older form, the value everywhere else."""
    assert "priority" not in row_view(_ticket("z-old", "UNKNOWN"))
    assert "priority" not in row_view({**_ticket("z-old-p", "UNKNOWN"), "project": {"priority": "HIGH"}})
    assert row_view(_ticket("z-low", "LOW"))["priority"] == "LOW"
    assert row_view(_ticket("j-1", "UNKNOWN", connector="JIRA"))["priority"] == "UNKNOWN"
