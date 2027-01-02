"""Core fields a connector stores for every record of the field's types (``carried_fields.CORE_FIELD_WRITERS``): a record
of another connector that holds no value for one may have one at its source, so it is unknown, never "no value". A stored
value always decides, and a field the table does not name is judged as before (``docs/record-query.md``)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops import record_query as op
from app.config.constants.arangodb import Connectors
from app.connectors.sources.atlassian.jira.enrichment.record_identifiers import (
    JIRA_CONNECTORS,
)
from app.modules.retrieval.carried_fields import (
    CORE_FIELD_WRITERS,
    unwritten_by_connector,
)
from app.modules.retrieval.record_fields import FIELDS
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import (
    NO_VALUE,
    VALUE_UNKNOWN,
    evaluate_all,
    tally,
    without_group,
)
from app.modules.retrieval.record_query.model import RecordQuery, day_start_ms

JIRA, LINEAR, ZENDESK = Connectors.JIRA.value, Connectors.LINEAR.value, Connectors.ZENDESK.value
DUE = day_start_ms("2026-03-10")
SOURCES = Path(__file__).resolve().parents[4] / "app" / "connectors" / "sources"

# The connectors whose code passes a due date to a record and that do not store a due date on every record of its types yet, by
# why. A writer found by the guard below goes in ``CORE_FIELD_WRITERS["due"]`` or here.
DUE_NOT_YET: dict[str, str] = {
    # Tickets stored before it wrote the field are not known to be written again.
    ZENDESK: "tickets stored before it wrote due dates",
    # A case stores none; only a task does, and a task is not of the field's types.
    Connectors.SALESFORCE.value: "a case stores no due date",
    # The pushed item's fields are its pusher's: nothing says one left out means the item has none.
    Connectors.CUSTOM_SOURCE.value: "a pushed item may leave its due date out",
}
# The source folder of each connector whose code passes a due date to a record, to the connector names that code
# writes under (a personal connector subclasses the team one).
_FOLDER_CONNECTORS: dict[str, tuple[str, ...]] = {
    "atlassian/jira_cloud": (JIRA, Connectors.JIRA_PERSONAL.value, Connectors.JIRA_CLOUD_PERSONAL.value),
    "atlassian/jira_data_center": (Connectors.JIRA_DATA_CENTER.value, Connectors.JIRA_DATA_CENTER_PERSONAL.value),
    "gitlab": (Connectors.GITLAB.value, Connectors.GITLAB_PERSONAL.value),
    "linear": (LINEAR,),
    "salesforce": (Connectors.SALESFORCE.value,),
    "zendesk": (ZENDESK,),
    "custom_source": (Connectors.CUSTOM_SOURCE.value,),
}
# A record's due date passed by keyword, or in the keywords a builder spreads into one.
_PASSES_DUE = re.compile(r"""\bdue_date=|["']due_date["']\s*:""")


def _ticket(key: str, connector: str, *, due: int | None = None, node: bool = True,
            record_type: str = "TICKET") -> dict[str, Any]:
    return {"_key": key, "recordName": key, "recordType": record_type, "connectorName": connector,
            "ticket": {"status": "OPEN", "dueAt": due} if node else None, "project": None, "deal": None,
            "pullRequest": None, "people": [], "organizations": [], "links": []}


def _file(key: str) -> dict[str, Any]:
    return {"_key": key, "recordName": key, "recordType": "FILE", "connectorName": "DRIVE", "ticket": None,
            "people": [], "organizations": [], "links": []}


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


MISSING, PRESENT = {"field": "due", "missing": True}, {"field": "due", "missing": False}
IN_MARCH = {"field": "due", "from": "2026-03-01", "to": "2026-03-31"}


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(q(where=[cond]).where, row).value


def _group(row: dict[str, Any]) -> str:
    (why,) = without_group(q(group_by={"month": "due"}), [row])
    return why


# -- a Zendesk ticket


def test_a_zendesk_ticket_with_no_due_date_is_unknown_for_every_question_about_it() -> None:
    row = _ticket("z", ZENDESK)
    for cond in (MISSING, PRESENT, IN_MARCH, {"not": IN_MARCH}):
        assert _verdict(cond, row) is None, cond
    assert _group(row) == VALUE_UNKNOWN
    found = tally(q(where=[MISSING]), [row])
    assert not found.matched and found.unknown == {"due": 1} and not found.lacking


def test_a_zendesk_ticket_with_a_stored_due_date_is_decided_by_it() -> None:
    row = _ticket("z", ZENDESK, due=DUE)
    assert _verdict(IN_MARCH, row) is True
    assert _verdict(PRESENT, row) is True
    assert _verdict(MISSING, row) is False
    assert _verdict({"field": "due", "from": "2026-04-01"}, row) is False
    assert without_group(q(group_by={"month": "due"}), [row]) == {}


def test_a_zendesk_ticket_without_its_node_is_unknown_too() -> None:
    row = _ticket("z", ZENDESK, node=False)
    assert _verdict(IN_MARCH, row) is None and _verdict(MISSING, row) is None


# -- what is unchanged


# JIRA PERSONAL: the name Jira Cloud personal tickets synced before its rename still carry.
@pytest.mark.parametrize("connector", [JIRA, Connectors.JIRA_PERSONAL.value, LINEAR])
def test_a_writers_ticket_with_no_due_date_has_none(connector: str) -> None:
    assert connector in CORE_FIELD_WRITERS["due"]
    row = _ticket("t", connector)
    assert _verdict(MISSING, row) is True
    assert _verdict(PRESENT, row) is False
    assert _verdict(IN_MARCH, row) is False
    assert _group(row) == NO_VALUE
    found = tally(q(where=[IN_MARCH]), [row])
    assert not found.unknown and found.lacking == {"due": 1}


@pytest.mark.parametrize("connector", [JIRA, LINEAR])
def test_a_writers_ticket_with_a_due_date_is_decided_by_it(connector: str) -> None:
    row = _ticket("t", connector, due=DUE)
    assert (_verdict(IN_MARCH, row), _verdict(PRESENT, row), _verdict(MISSING, row)) == (True, True, False)


def test_a_file_is_judged_as_before() -> None:
    row = _file("f")
    assert _verdict(MISSING, row) is True
    assert _verdict(PRESENT, row) is False
    assert _verdict(IN_MARCH, row) is False
    assert _group(row) == NO_VALUE


def test_a_field_the_table_does_not_name_is_judged_as_before() -> None:
    assert "points" not in CORE_FIELD_WRITERS and not unwritten_by_connector("points", ZENDESK)
    row = _ticket("z", ZENDESK)
    assert _verdict({"field": "points", "missing": True}, row) is True
    assert _verdict({"field": "points", "from": 1}, row) is False


# -- the answer over a mixed scope


def test_a_mixed_jira_and_zendesk_scope_does_not_tell_its_total_as_exact() -> None:
    rows = [_ticket("j1", JIRA), _ticket("j2", JIRA, due=DUE), _ticket("z1", ZENDESK), _ticket("z2", ZENDESK, due=DUE)]
    query = q(where=[MISSING])
    result = engine._result(query, rows, approximate=False)
    assert (result.total, result.unknown) == (1, {"due": 1})
    text = op.render(query, result)
    assert "1 with due unknown; neither a match nor a miss" in text
    grouped = q(group_by={"month": "due"})
    text = op.render(grouped, engine._result(grouped, rows, approximate=False))
    assert "unknown (due not stored): 1" in text and "(no due): 1" in text
    # Over Jira alone nothing is unknown.
    jira = [r for r in rows if r["connectorName"] == JIRA]
    assert engine._result(query, jira, approximate=False).unknown == {}


# -- guards


def test_every_connector_that_passes_a_due_date_is_a_writer_or_named_as_not_yet() -> None:
    assert _PASSES_DUE.search('due_date=x') and _PASSES_DUE.search('{"due_date": x}') and not _PASSES_DUE.search("due_date = x")
    passing = {str(p.relative_to(SOURCES).parent) for p in SOURCES.rglob("*.py")
               if _PASSES_DUE.search(p.read_text(encoding="utf-8"))}
    unknown = passing - set(_FOLDER_CONNECTORS)
    assert not unknown, f"a new due_date writer: add it to CORE_FIELD_WRITERS['due'] or DUE_NOT_YET: {sorted(unknown)}"
    for folder in passing:
        for name in _FOLDER_CONNECTORS[folder]:
            assert (name in CORE_FIELD_WRITERS["due"]) != (name in DUE_NOT_YET), name


def test_every_name_a_jira_record_is_stored_under_is_a_due_writer() -> None:
    """A writer's records keep the name they were synced under: one renamed since is a writer under both."""
    assert {c.value for c in JIRA_CONNECTORS} <= CORE_FIELD_WRITERS["due"]


def test_zendesk_writes_no_core_field_while_nothing_stamps_that_its_records_were_rewritten() -> None:
    app = SOURCES.parent.parent
    stamped = [p for p in app.rglob("*.py") if "coreFieldsCompleted" in p.read_text(encoding="utf-8")]
    if not stamped:
        assert all(ZENDESK not in writers for writers in CORE_FIELD_WRITERS.values())


def test_every_field_in_the_table_is_registered_and_every_member_is_a_connector() -> None:
    names = {c.value for c in Connectors}
    for field_name, writers in CORE_FIELD_WRITERS.items():
        assert field_name in FIELDS, field_name
        assert FIELDS[field_name].record_types, field_name
        assert writers and writers <= names, writers - names
