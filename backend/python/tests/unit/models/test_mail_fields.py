"""The shared mail fields: who writes them, how a record carries them, and that the store schema takes each one."""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import Connectors, OriginTypes
from app.models import mail_fields
from app.models.entities import MailRecord, RecordType
from app.models.mail_fields import (
    MAIL_FIELD_PROPERTIES,
    address_fields,
    writes_mail_fields,
)
from app.schema.arango.documents import mail_record_schema
from app.utils.mail_address import MAIL_RECIPIENTS_STORED_MAX

if TYPE_CHECKING:
    import pytest

VALUES = {
    "from_address": "a@x.com", "from_domain": "x.com", "to_addresses": ["b@y.com"], "cc_addresses": [],
    "recipient_domains": ["y.com"], "has_attachments": False, "is_draft": False, "received_at_timestamp": 1,
    "mailbox_id": "mbx-1", "recipients_partial": False,
}


def _record(connector: Connectors = Connectors.OUTLOOK, **fields: object) -> MailRecord:
    return MailRecord(
        id="r1", org_id="o1", record_name="s", record_type=RecordType.MAIL, external_record_id="m1", version=0,
        origin=OriginTypes.CONNECTOR, connector_name=connector, connector_id="c1", **fields,
    )


def test_both_outlook_and_both_gmail_connectors_write_them() -> None:
    # Each connector is added by its own reviewed change, a release after the schema that accepts the fields.
    assert frozenset({
        Connectors.OUTLOOK, Connectors.OUTLOOK_INDIVIDUAL, Connectors.GOOGLE_MAIL, Connectors.GOOGLE_MAIL_WORKSPACE,
    }) == mail_fields.MAIL_FIELD_WRITERS


def test_the_schema_accepts_every_field_a_record_writes() -> None:
    assert set(MAIL_FIELD_PROPERTIES.values()) <= set(mail_record_schema["rule"]["properties"])


def test_the_gate_takes_a_member_or_its_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mail_fields, "MAIL_FIELD_WRITERS", frozenset({Connectors.OUTLOOK}))
    assert writes_mail_fields(Connectors.OUTLOOK) and writes_mail_fields(Connectors.OUTLOOK.value)
    assert not writes_mail_fields(Connectors.GOOGLE_MAIL)


def test_a_record_outside_the_gate_writes_none_of_them(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mail_fields, "MAIL_FIELD_WRITERS", frozenset({Connectors.OUTLOOK}))
    doc = _record(Connectors.GOOGLE_MAIL, **VALUES).to_arango_record()
    assert not set(MAIL_FIELD_PROPERTIES.values()) & set(doc)


def test_a_writer_writes_each_known_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mail_fields, "MAIL_FIELD_WRITERS", frozenset({Connectors.OUTLOOK}))
    doc = _record(**VALUES).to_arango_record()
    assert {MAIL_FIELD_PROPERTIES[k]: v for k, v in VALUES.items()} == {p: doc[p] for p in MAIL_FIELD_PROPERTIES.values()}


def test_a_gmail_record_writes_each_known_value_and_leaves_an_unknown_one_out() -> None:
    for connector in (Connectors.GOOGLE_MAIL, Connectors.GOOGLE_MAIL_WORKSPACE):
        doc = _record(connector, **VALUES).to_arango_record()
        assert {MAIL_FIELD_PROPERTIES[k]: v for k, v in VALUES.items()} == {p: doc[p] for p in MAIL_FIELD_PROPERTIES.values()}
        unread = _record(connector, **(VALUES | {"to_addresses": None, "has_attachments": None})).to_arango_record()
        assert "toAddresses" not in unread and "hasAttachments" not in unread, connector


def test_an_unknown_value_is_left_out_never_null(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mail_fields, "MAIL_FIELD_WRITERS", frozenset({Connectors.OUTLOOK}))
    doc = _record().to_arango_record()
    assert not set(MAIL_FIELD_PROPERTIES.values()) & set(doc)


def test_a_stored_mail_reads_its_fields_back() -> None:
    mail_doc = {"threadId": "t", "isParent": False, **{MAIL_FIELD_PROPERTIES[k]: v for k, v in VALUES.items()}}
    record_doc = {
        "_key": "r1", "orgId": "o1", "recordName": "s", "recordType": "MAIL", "externalRecordId": "m1",
        "version": 0, "origin": "CONNECTOR", "connectorName": Connectors.OUTLOOK.value, "connectorId": "c1",
        "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }
    record = MailRecord.from_arango_record(mail_doc, record_doc)
    assert {k: getattr(record, k) for k in VALUES} == VALUES


def test_unread_recipient_lists_stay_unknown() -> None:
    fields = address_fields("a@x.com", None, ["c@z.com"])
    assert fields["to_addresses"] is None
    assert fields["cc_addresses"] == ["c@z.com"]
    # Without the To list the recipient domains are not known either.
    assert fields["recipient_domains"] is None


def test_a_malformed_recipient_entry_does_not_swallow_its_neighbour() -> None:
    fields = address_fields("a@x.com", ["bad@example.com (", "good@example.com"], ['"open', "c@z.com"])
    assert fields["to_addresses"] == ["good@example.com"]
    assert fields["cc_addresses"] == ["c@z.com"]
    assert fields["recipient_domains"] == ["example.com", "z.com"]


def test_a_header_string_is_read_as_one_header() -> None:
    fields = address_fields("a@x.com", '"Doe, John" <j@x.com>, b@y.com', "")
    assert fields["to_addresses"] == ["j@x.com", "b@y.com"]
    assert fields["cc_addresses"] == []


def test_recipient_domains_come_from_every_recipient_not_the_cut_lists() -> None:
    # A list at the stored maximum is read as cut; the domains list is not at the maximum, so it must be complete.
    to = [f"u{i}@x.com" for i in range(MAIL_RECIPIENTS_STORED_MAX)] + ["late@y.com"]
    fields = address_fields("a@x.com", to, [])
    assert len(fields["to_addresses"]) == MAIL_RECIPIENTS_STORED_MAX
    assert fields["recipient_domains"] == ["x.com", "y.com"]


def test_a_recipient_list_with_no_address_in_it_is_unknown_not_empty() -> None:
    # Graph named a recipient (a legacy DN) but no address: the mail did have a To recipient.
    fields = address_fields("a@x.com", ["/O=EXCHANGELABS/OU=X/CN=RECIPIENTS/CN=JDOE"], [])
    assert fields["to_addresses"] is None
    assert fields["cc_addresses"] == []
    assert fields["recipient_domains"] is None


def test_an_unknown_recipient_list_is_not_written_and_reads_back_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mail_fields, "MAIL_FIELD_WRITERS", frozenset({Connectors.OUTLOOK}))
    fields = address_fields("a@x.com", ["/O=EXCHANGELABS/OU=X/CN=RECIPIENTS/CN=JDOE"], [])
    doc = _record(**fields).to_arango_record()
    assert "toAddresses" not in doc and "recipientDomains" not in doc
    assert doc["ccAddresses"] == []
    record_doc = {
        "_key": "r1", "orgId": "o1", "recordName": "s", "recordType": "MAIL", "externalRecordId": "m1",
        "version": 0, "origin": "CONNECTOR", "connectorName": Connectors.OUTLOOK.value, "connectorId": "c1",
        "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }
    record = MailRecord.from_arango_record({"threadId": "t", "isParent": False, **doc}, record_doc)
    assert record.to_addresses is None and record.recipient_domains is None and record.cc_addresses == []


def test_a_quoted_empty_group_is_a_known_empty_list() -> None:
    fields = address_fields(None, '"Undisclosed recipients":;', "")
    assert fields["to_addresses"] == [] and fields["recipient_domains"] == []
