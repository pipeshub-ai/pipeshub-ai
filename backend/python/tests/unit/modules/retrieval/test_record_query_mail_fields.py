"""Mail fields in the record query: ``subject`` reads the Mail node a store returns in the row's ``mail`` part, matches
the whole subject only, and a mail whose row carries no ``mail`` part (a store that does not read the node) is unknown,
never a miss: a total over it is never an exact zero."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from app.agents.actions.knowledge_graph.ops.record_query import field_guide, type_fields_guide
from app.config.constants.arangodb import Connectors
from app.connectors.sources.microsoft.common.outlook_constants import OutlookDefaults
from app.models.entities import MailRecord, RecordType
from app.modules.retrieval.record_fields import MAIL_TYPES
from app.schema.arango.documents import mail_record_schema
from app.modules.dashboards.generated import enums as dashboard_enums
from app.modules.record_index import projection as record_index_projection
from app.modules.retrieval.record_fields import FIELDS, ROW_SECTIONS, FieldKind, Store
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.evaluate import evaluate_all, field_value
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.common.record_query_rows import PUSHED_LIST_PROPERTIES

SUBJECT = "Quarterly Budget Review"


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _row(key: str, record_type: str = "MAIL", **parts: object) -> dict[str, Any]:
    return {"_key": key, "recordName": key, "recordType": record_type, "connectorName": "OUTLOOK", "createdAt": 0,
            "updatedAt": 0, "ticket": None, "project": None, "deal": None, "people": [], "organizations": [],
            "links": [], **parts}


def _mail(key: str, subject: str | None = SUBJECT, record_type: str = "MAIL") -> dict[str, Any]:
    return _row(key, record_type, mail={"subject": subject})


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(q(where=[cond]).where, row).value


def test_subject_is_a_text_field_of_the_mail_node_for_mail_and_group_mail() -> None:
    subject = FIELDS["subject"]
    assert (subject.kind, subject.store, subject.property) == (FieldKind.TEXT, Store.MAIL, "subject")
    assert subject.record_types == frozenset({RecordType.MAIL.value, RecordType.GROUP_MAIL.value})
    assert ROW_SECTIONS[Store.MAIL] == "mail"
    assert "never one word" in subject.description and "text.phrases" not in subject.description


def test_subject_is_a_property_the_mail_model_writes() -> None:
    written = MailRecord(org_id="o", record_name="m", record_type=RecordType.MAIL, external_record_id="x", version=1,
                         origin="CONNECTOR", connector_name="OUTLOOK", connector_id="c", subject=SUBJECT)
    assert written.to_arango_record()["subject"] == SUBJECT
    # The shared mail fields are written once their connector is listed as a writer; the schema accepts them already.
    assert {f.property for f in FIELDS.values() if f.store is Store.MAIL} <= set(mail_record_schema["rule"]["properties"])


@pytest.mark.parametrize("record_type", ["MAIL", "GROUP_MAIL"])
def test_the_whole_subject_matches_whatever_its_case(record_type: str) -> None:
    row = _mail("m1", record_type=record_type)
    assert field_value(row, "subject") == SUBJECT
    assert _verdict({"field": "subject", "in": ["quarterly budget review"]}, row) is True
    assert _verdict({"field": "subject", "in": [SUBJECT.upper()]}, row) is True


def test_a_word_of_the_subject_is_no_match() -> None:
    assert _verdict({"field": "subject", "in": ["budget"]}, _mail("m1")) is False


def test_a_mail_with_an_empty_subject_has_none() -> None:
    blank = _mail("m1", subject="")
    assert field_value(blank, "subject") is None
    assert _verdict({"field": "subject", "missing": True}, blank) is True
    assert _verdict({"field": "subject", "in": [SUBJECT]}, blank) is False


@pytest.mark.parametrize("placeholder", [OutlookDefaults.SUBJECT, "(No Subject)", " no subject "])
def test_a_connectors_placeholder_for_no_subject_is_no_subject(placeholder: str) -> None:
    # Outlook stores OutlookDefaults.SUBJECT and Gmail "(No Subject)" for a mail that has none.
    row = _mail("m1", subject=placeholder)
    assert field_value(row, "subject") is None
    assert _verdict({"field": "subject", "missing": True}, row) is True
    assert _verdict({"field": "subject", "missing": False}, row) is False


def test_grouping_by_subject_keeps_a_mail_not_read_out_of_the_mails_without_one() -> None:
    rows = [_mail("m1"), _mail("m2", subject=""), _row("m3")]
    result = engine._result(q(group_by={"field": "subject"}), rows, approximate=False, app_names={})
    assert [(g.key, g.count) for g in result.groups] == [(SUBJECT, 1)]
    assert sorted((g.label, g.count) for g in result.unassigned) == [("(no subject)", 1), ("unknown (subject not read)", 1)]
    assert result.other_groups_at_least


def test_a_mail_whose_row_has_no_mail_part_is_unknown_never_a_miss() -> None:
    # A store whose rows do not read the Mail node: no mail of it may count as a known miss.
    unread = _row("m1")
    verdict = evaluate_all(q(where=[{"field": "subject", "in": [SUBJECT]}]).where, unread)
    assert verdict.value is None and "subject" in verdict.unknown_fields
    assert _verdict({"not": {"field": "subject", "in": [SUBJECT]}}, unread) is None


def test_a_total_over_mails_no_row_of_which_reads_the_mail_node_is_not_an_exact_zero() -> None:
    rows = [_row("m1"), _row("m2"), _mail("m3", subject="Other")]
    result = engine._result(q(where=[{"field": "subject", "in": [SUBJECT]}]), rows, approximate=False, app_names={})
    assert result.total == 0
    assert sum(result.unknown.values()) == 2


def test_a_total_counts_the_mails_with_the_subject() -> None:
    rows = [_mail("m1"), _mail("m2", subject=SUBJECT.lower()), _mail("m3", subject="Re: " + SUBJECT), _mail("m4", "")]
    result = engine._result(q(where=[{"field": "subject", "in": [SUBJECT]}]), rows, approximate=False, app_names={})
    assert result.total == 2 and not result.unknown


def test_a_record_that_is_no_mail_never_matches_a_subject() -> None:
    ticket = _row("t1", "TICKET", ticket={"status": "OPEN"})
    assert _verdict({"field": "subject", "in": [SUBJECT]}, ticket) is False


def test_a_subject_condition_is_left_to_the_evaluator_and_scans_mail_only() -> None:
    assert pushdown(q(where=[{"field": "subject", "in": [SUBJECT]}])) == {"record_types": sorted(MAIL_TYPES)}


def test_the_describe_line_of_mail_says_subject_is_matched_whole_and_the_base_text_leaves_it_out() -> None:
    # Phrases read a record's body text, not its subject: no text may send a subject's words there.
    assert "subject (a mail's whole subject line, never one word of it)" in type_fields_guide("MAIL")
    assert "subject" not in field_guide().split(", ") and "subject" not in field_guide()


GMAIL_CONNECTORS = (Connectors.GOOGLE_MAIL.value, Connectors.GOOGLE_MAIL_WORKSPACE.value)


@pytest.mark.parametrize("connector", GMAIL_CONNECTORS)
def test_a_gmail_mail_reads_its_subject_as_unknown_whatever_it_stores(connector: str) -> None:
    # No mail field is answered for a Gmail record yet: never a match, never a zero, never "has no subject".
    row = _mail("g1") | {"connectorName": connector}
    assert field_value(row, "subject") is None
    for cond in ({"field": "subject", "in": [SUBJECT]}, {"field": "subject", "in": ["Other"]},
                 {"field": "subject", "missing": True}, {"field": "subject", "missing": False},
                 {"not": {"field": "subject", "in": [SUBJECT]}}):
        verdict = evaluate_all(q(where=[cond]).where, row)
        assert verdict.value is None and verdict.unknown_fields == frozenset({"subject"}), cond
    placeholder = _mail("g2", subject="(No Subject)") | {"connectorName": connector}
    assert _verdict({"field": "subject", "missing": True}, placeholder) is None


def test_a_total_over_gmail_mail_is_never_an_exact_zero_and_a_grouping_puts_it_with_the_unread() -> None:
    gmail = _mail("g1") | {"connectorName": Connectors.GOOGLE_MAIL.value}
    rows = [gmail, _mail("o1")]
    total = engine._result(q(where=[{"field": "subject", "in": [SUBJECT]}]), rows, approximate=False, app_names={})
    assert total.total == 1 and total.unknown == {"subject": 1}
    grouped = engine._result(q(group_by={"field": "subject"}), rows, approximate=False, app_names={})
    assert [(g.key, g.count) for g in grouped.groups] == [(SUBJECT, 1)]
    assert [(g.label, g.count) for g in grouped.unassigned] == [("unknown (subject not read)", 1)]


@pytest.mark.parametrize("missing", [True, False])
def test_missing_on_a_mail_whose_row_has_no_mail_part_is_unknown(missing: bool) -> None:
    verdict = evaluate_all(q(where=[{"field": "subject", "missing": missing}]).where, _row("m1"))
    assert verdict.value is None and verdict.unknown_fields == frozenset({"subject"})


def test_a_record_that_is_no_mail_neither_lacks_nor_carries_a_subject() -> None:
    # As a mail has no file size to lack: the field is not one of the record's.
    ticket = _row("t1", "TICKET", ticket={"status": "OPEN"})
    assert _verdict({"field": "subject", "missing": True}, ticket) is False
    assert _verdict({"field": "subject", "missing": False}, ticket) is False


def test_subject_is_served_by_no_index_and_offered_to_no_dashboard() -> None:
    # The first index reader of subject brings its own re-projection; until then neither path may serve it.
    assert "subject" in dashboard_enums.NOT_OFFERED
    offered = {*dashboard_enums.FIXED_FIELDS, *dashboard_enums.FREE_FIELDS, *dashboard_enums.DATE_FIELDS,
               *dashboard_enums.NUMBER_FIELDS}
    assert "subject" not in offered
    assert "subject" not in PUSHED_LIST_PROPERTIES
    assert pushdown(q(where=[{"field": "subject", "in": [SUBJECT]}, {"field": "subject", "missing": True}])) == {
        "record_types": sorted(MAIL_TYPES)}
    app_root = Path(record_index_projection.__file__).resolve().parents[2]
    index_reads = re.compile(r"\b(KeywordIn|NumberRange|DateRange)\(")
    readers = sorted(str(p.relative_to(app_root)) for p in app_root.rglob("*.py")
                     if index_reads.search(p.read_text(encoding="utf-8")) and "services/vector_db" not in str(p))
    assert readers == [], "an index reader of core fields must gate subject (Gmail) and carry its re-projection"
