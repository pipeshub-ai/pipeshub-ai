"""A mail's own state in the record query: ``is_read``, ``flag_status`` and ``importance``.

Each reads a property of the Mail node a store returns in the row's ``mail`` part (generation 2 of the mails rule).
Absent is unknown, never "none" or FALSE; a Gmail record answers none of them. The ``mail`` pushdown prunes known
misses only, so a pushed answer equals the evaluator's.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import Connectors
from app.models.mail_state import (
    MAIL_FLAG_STATUSES,
    MAIL_IMPORTANCES,
    MAIL_STATE_PROPERTIES,
)
from app.modules.retrieval import record_fields
from app.modules.retrieval.record_fields import (
    FIELDS,
    MAIL_FIELDS_NOT_ANSWERED,
    MAIL_TYPES,
    FieldKind,
    Store,
)
from app.modules.retrieval.record_query.evaluate import evaluate_all, field_value
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.schema.arango.documents import mail_record_schema
from app.services.graph_db.common.record_query_rows import pushed_mail_properties

STATE_FIELDS = {"is_read": "isRead", "flag_status": "flagStatus", "importance": "importance"}
STATE = {"isRead": False, "flagStatus": "FLAGGED", "importance": "HIGH"}
# A value each field matches on STATE, as a question may write it, and one it misses.
ASKED = {"is_read": "false", "flag_status": "flagged", "importance": "High"}
MISSED = {"is_read": "TRUE", "flag_status": "NONE", "importance": "LOW"}


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _row(key: str, mail: dict[str, Any] | None, *, connector: str = Connectors.OUTLOOK.value,
         record_type: str = "MAIL") -> dict[str, Any]:
    return {"_key": key, "recordName": key, "recordType": record_type, "connectorName": connector, "createdAt": 0,
            "updatedAt": 0, "ticket": None, "project": None, "deal": None, "mail": mail, "people": [],
            "organizations": [], "links": []}


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(q(where=[cond]).where, row).value


@pytest.mark.parametrize(("name", "prop"), STATE_FIELDS.items())
def test_each_field_reads_a_state_property_the_mails_rule_accepts_and_is_lazy(name: str, prop: str) -> None:
    spec = FIELDS[name]
    assert (spec.store, spec.record_types, spec.kind, spec.property) == (Store.MAIL, MAIL_TYPES, FieldKind.VALUE, prop)
    assert spec.lazy and spec.missing_is_unknown
    assert prop in mail_record_schema["rule"]["properties"]
    assert prop in MAIL_STATE_PROPERTIES.values()


def test_the_offered_values_are_the_ones_the_mails_rule_stores() -> None:
    assert FIELDS["flag_status"].values == MAIL_FLAG_STATUSES
    assert FIELDS["importance"].values == MAIL_IMPORTANCES
    assert FIELDS["is_read"].values == record_fields.FLAG_VALUES and FIELDS["is_read"].flag


@pytest.mark.parametrize("name", STATE_FIELDS)
def test_a_stored_state_matches_what_it_holds_and_misses_what_it_does_not(name: str) -> None:
    row = _row("m", STATE)
    assert _verdict({"field": name, "in": [ASKED[name]]}, row) is True
    assert _verdict({"field": name, "in": [MISSED[name]]}, row) is False


def test_the_read_values_as_stored() -> None:
    row = _row("m", STATE)
    assert [field_value(row, n) for n in STATE_FIELDS] == ["FALSE", "FLAGGED", "HIGH"]
    assert field_value(_row("m", {**STATE, "isRead": True, "flagStatus": "NONE"}), "is_read") == "TRUE"


@pytest.mark.parametrize("name", STATE_FIELDS)
def test_an_absent_state_is_unknown_never_a_miss(name: str) -> None:
    for row in (_row("old", {"threadId": "t"}), _row("no-part", None)):
        assert _verdict({"field": name, "in": [ASKED[name]]}, row) is None
        assert _verdict({"field": name, "in": [MISSED[name]]}, row) is None
        assert _verdict({"field": name, "missing": True}, row) is None


def test_none_is_a_known_flag_not_an_absent_one() -> None:
    assert _verdict({"field": "flag_status", "in": ["NONE"]}, _row("m", {**STATE, "flagStatus": "NONE"})) is True
    assert _verdict({"field": "flag_status", "missing": True}, _row("m", {**STATE, "flagStatus": "NONE"})) is False


@pytest.mark.parametrize("name", STATE_FIELDS)
def test_a_connector_that_answers_no_mail_field_is_unknown_whatever_it_stores(name: str) -> None:
    gmail = _row("g", STATE, connector=next(iter(MAIL_FIELDS_NOT_ANSWERED)))
    assert _verdict({"field": name, "in": [ASKED[name]]}, gmail) is None


def test_a_value_outside_the_offered_list_is_refused() -> None:
    with pytest.raises(ValueError, match="no value"):
        q(where=[{"field": "flag_status", "in": ["pinned"]}])


# ---------------------------------------------------------------- pushdown


def test_a_state_condition_goes_down_as_a_mail_entry_and_scans_mail_only() -> None:
    pushed = pushdown(q(where=[{"field": "is_read", "in": ["FALSE"]}, {"field": "flag_status", "in": ["flagged"]},
                               {"field": "importance", "in": ["HIGH", "NORMAL"]}]))
    assert pushed["mail"] == [{"properties": ["isRead"], "values": [False]},
                              {"properties": ["flagStatus"], "values": ["FLAGGED"]},
                              {"properties": ["importance"], "values": ["HIGH", "NORMAL"]}]
    assert pushed["record_types"] == sorted(MAIL_TYPES)
    for entry in pushed["mail"]:
        assert pushed_mail_properties(entry) == [(entry["properties"][0], False)]


def _store_keeps(pushed: dict[str, Any], row: dict[str, Any]) -> bool:
    """What a store's prune keeps, by the rule the providers implement (``Pushdown.mail``)."""
    mail = row.get("mail")
    if not mail or row["connectorName"] in MAIL_FIELDS_NOT_ANSWERED:
        return True
    for entry in pushed.get("mail", []):
        prop = entry["properties"][0]
        if mail.get(prop) is not None and mail[prop] not in entry["values"]:
            return False
    return True


_ROWS = [
    _row("read", {**STATE, "isRead": True, "flagStatus": "NONE", "importance": "LOW"}), _row("unread", STATE),
    _row("old", {"threadId": "t"}), _row("gmail", STATE, connector=Connectors.GOOGLE_MAIL.value), _row("no-part", None),
]


@pytest.mark.parametrize("where", [
    *([{"field": n, "in": [ASKED[n]]}] for n in STATE_FIELDS),
    *([{"field": n, "in": [MISSED[n]]}] for n in STATE_FIELDS),
])
def test_the_prune_drops_only_known_misses(where: list[dict[str, Any]]) -> None:
    query = q(where=where)
    pushed = pushdown(query)
    assert pushed["mail"]
    for row in _ROWS:
        verdict = evaluate_all(query.where, row).value
        if not _store_keeps(pushed, row):
            assert verdict is False, row["_key"]
