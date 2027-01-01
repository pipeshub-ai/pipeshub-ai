"""Outlook mails carry the shared mail fields, read from what the delta read already selects; both Outlook connectors
are listed as writers, so the store gets them and the record query answers each one from them."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.email_address import EmailAddress
from msgraph.generated.models.message import Message
from msgraph.generated.models.recipient import Recipient

from app.config.constants.arangodb import Connectors
from app.connectors.sources.microsoft.common.outlook_constants import OutlookAPIFields
from app.connectors.sources.microsoft.common.outlook_folders import mail_core_fields
from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
from app.connectors.sources.microsoft.outlook_individual.connector import (
    OutlookIndividualConnector,
)
from app.models import mail_fields
from app.modules.retrieval.record_query.evaluate import evaluate_all
from app.modules.retrieval.record_query.model import RecordQuery
from app.services.graph_db.postgres import record_query as pg_record_query
from tests.support.data_store import runs_in_its_transaction

SENT = datetime(2026, 3, 1, 9, 5, tzinfo=timezone.utc)
RECEIVED = datetime(2026, 3, 1, 9, 6, 30, tzinfo=timezone.utc)
LEGACY_DN = "/O=EXCHANGELABS/OU=EXCHANGE ADMINISTRATIVE GROUP (FYDIBOHF23SPDLT)/CN=RECIPIENTS/CN=0A1B-JDOE"


def _r(address: str | None, name: str | None = None) -> Recipient:
    return Recipient(email_address=EmailAddress(address=address, name=name))


def _message(**overrides: object) -> Message:
    fields: dict[str, object] = {
        "id": "msg-1", "subject": "Quote", "change_key": "ck", "body_preview": "hi", "web_link": "https://outlook/msg-1",
        "from_": _r("Maria.Lopez@Acme.COM", "Maria Lopez"), "sender": _r("assistant@acme.com"),
        "to_recipients": [_r("Ops@Bücher.de"), _r(LEGACY_DN), _r("ops@bücher.de")],
        "cc_recipients": [_r("pat@partner.example")], "bcc_recipients": [_r("hidden@acme.com")],
        "conversation_id": "conv-1", "internet_message_id": "<1@x>", "has_attachments": True, "is_draft": False,
        "sent_date_time": SENT, "received_date_time": RECEIVED, "last_modified_date_time": RECEIVED,
        "created_date_time": SENT,
    }
    fields.update(overrides)
    return Message(**fields)


class TestFieldsFromGraph:
    def test_every_field_comes_from_the_selected_set(self) -> None:
        selected = set(OutlookAPIFields.MESSAGE_SELECT_FIELDS)
        assert {"from", "toRecipients", "ccRecipients", "hasAttachments", "isDraft", "receivedDateTime"} <= selected

    def test_a_mail_gives_the_stored_forms(self) -> None:
        fields = mail_core_fields(_message(), "mbx-object-id")
        assert fields == {
            "from_address": "maria.lopez@acme.com",
            "from_domain": "acme.com",
            # The legacy DN is not an address; the repeat in another case is one address.
            "to_addresses": ["ops@xn--bcher-kva.de"],
            "cc_addresses": ["pat@partner.example"],
            "recipient_domains": ["xn--bcher-kva.de", "partner.example"],
            "has_attachments": True,
            "is_draft": False,
            "received_at_timestamp": int(RECEIVED.timestamp() * 1000),
            "mailbox_id": "mbx-object-id",
            # ...so the To list is partly parsed.
            "recipients_partial": True,
        }

    def test_the_sender_is_from_not_the_delegate(self) -> None:
        assert mail_core_fields(_message(), None)["from_address"] == "maria.lopez@acme.com"

    def test_bcc_is_never_a_shared_field(self) -> None:
        fields = mail_core_fields(_message(), None)
        assert "hidden@acme.com" not in [*fields["to_addresses"], *fields["cc_addresses"]]

    def test_what_graph_did_not_return_stays_unknown(self) -> None:
        fields = mail_core_fields(
            _message(from_=None, to_recipients=None, cc_recipients=None, has_attachments=None, is_draft=None,
                     received_date_time=None),
            None,
        )
        assert set(fields.values()) == {None}

    def test_no_recipients_read_is_an_empty_list_not_unknown(self) -> None:
        fields = mail_core_fields(_message(to_recipients=[], cc_recipients=[]), None)
        assert fields["to_addresses"] == [] and fields["cc_addresses"] == [] and fields["recipient_domains"] == []

    def test_each_graph_recipient_is_parsed_on_its_own(self) -> None:
        # Joined into one header, the open comment swallowed the separator and the valid neighbour with it.
        fields = mail_core_fields(_message(to_recipients=[_r("bad@example.com ("), _r("good@example.com")]), None)
        assert fields["to_addresses"] == ["good@example.com"]
        assert fields["recipient_domains"] == ["example.com", "partner.example"]

    def test_recipients_that_are_only_legacy_dns_are_unknown_not_empty(self) -> None:
        fields = mail_core_fields(_message(to_recipients=[_r(LEGACY_DN)]), None)
        assert fields["to_addresses"] is None and fields["recipient_domains"] is None
        assert fields["cc_addresses"] == ["pat@partner.example"]

    def test_a_sender_that_is_a_legacy_dn_is_unknown(self) -> None:
        fields = mail_core_fields(_message(from_=_r(LEGACY_DN)), None)
        assert fields["from_address"] is None and fields["from_domain"] is None

    def test_a_mailbox_id_with_a_colon_is_not_stored(self) -> None:
        # The thread key is composed as <mailboxId>:<threadId> and split on the first colon.
        assert mail_core_fields(_message(), "a:b")["mailbox_id"] is None


def _processor() -> MagicMock:
    processor = MagicMock()
    processor.org_id = "org-1"
    return processor


def _team() -> OutlookConnector:
    return OutlookConnector(
        logging.getLogger("t"), _processor(), runs_in_its_transaction(MagicMock()), MagicMock(), "conn-1", "team", "u-1",
    )


def _personal() -> OutlookIndividualConnector:
    return OutlookIndividualConnector(
        logger=logging.getLogger("t"), data_entities_processor=_processor(),
        data_store_provider=runs_in_its_transaction(MagicMock()), config_service=MagicMock(),
        connector_id="conn-1", scope="PERSONAL", created_by="u-1",
    )


def _ready(c: OutlookConnector | OutlookIndividualConnector) -> OutlookConnector | OutlookIndividualConnector:
    c.indexing_filters = MagicMock()
    c.indexing_filters.is_enabled = MagicMock(return_value=True)
    c._get_existing_record = AsyncMock(return_value=None)
    return c


class TestConnectors:
    async def test_the_team_connector_names_the_mailbox_by_its_object_id(self) -> None:
        update = await _ready(_team())._process_single_email_with_folder(
            "org-1", "owner@acme.com", _message(), "folder-1", "Inbox", mailbox_id="mbx-object-id",
        )
        record = update.record
        assert record.mailbox_id == "mbx-object-id"
        assert record.from_address == "maria.lopez@acme.com"
        assert record.has_attachments is True
        assert record.received_at_timestamp == int(RECEIVED.timestamp() * 1000)

    async def test_the_personal_connector_leaves_the_mailbox_unknown(self) -> None:
        update = await _ready(_personal())._process_single_email_with_folder(
            "org-1", "owner@acme.com", _message(), "folder-1",
        )
        assert update.record.mailbox_id is None
        assert update.record.to_addresses == ["ops@xn--bcher-kva.de"]


class TestWriterGate:
    async def _record(self):  # noqa: ANN202
        update = await _ready(_team())._process_single_email_with_folder(
            "org-1", "owner@acme.com", _message(has_attachments=None), "folder-1", "Inbox", mailbox_id="mbx-1",
        )
        return update.record

    def test_both_outlook_connectors_are_writers(self) -> None:
        assert {Connectors.OUTLOOK, Connectors.OUTLOOK_INDIVIDUAL} <= mail_fields.MAIL_FIELD_WRITERS

    async def test_a_writer_writes_known_values_and_leaves_unknown_out(self) -> None:
        doc = (await self._record()).to_arango_record()
        assert doc["fromAddress"] == "maria.lopez@acme.com"
        assert doc["mailboxId"] == "mbx-1"
        assert "hasAttachments" not in doc
        assert all(doc[prop] is not None for prop in mail_fields.MAIL_FIELD_PROPERTIES.values() if prop in doc)


# ---------------------------------------------------------------- what the record query answers from what is written

# The properties every store's row returns in its ``mail`` part.
_ROW_MAIL_PROPERTIES = tuple(pg_record_query._TYPED["mail"][1])
# A value each field matches on the stored ``_message()`` of mailbox mbx-1, written as a question may write it.
_ASKED = {
    "subject": "quote", "sender_address": "Maria Lopez <Maria.Lopez@ACME.com>", "sender_domain": "ACME.com",
    "recipient_address": "pat@partner.example", "recipient_domain": "xn--bcher-kva.de", "has_attachment": "true",
    "thread": "mbx-1:conv-1", "content_state": "current",
}
# A value each field does not match on that mail.
_MISSED = {
    "subject": "Invoice", "sender_address": "someone@else.example", "sender_domain": "else.example",
    "recipient_address": "nobody@else.example", "recipient_domain": "else.example", "has_attachment": "false",
    "thread": "mbx-1:conv-2", "content_state": "draft",
}


def _row(doc: dict[str, Any], connector: Connectors = Connectors.OUTLOOK) -> dict[str, Any]:
    """The record query row a store returns for a stored Outlook mail."""
    return {"_key": "r1", "recordName": "Quote", "recordType": "MAIL", "connectorName": connector.value, "createdAt": 0,
            "updatedAt": 0, "ticket": None, "project": None, "deal": None, "people": [], "organizations": [],
            "links": [], "mail": {p: doc[p] for p in _ROW_MAIL_PROPERTIES if p in doc}}


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(RecordQuery.model_validate({"where": [cond]}).where, row).value


async def _stored(message: Message, *, personal: bool = False) -> dict[str, Any]:
    if personal:
        update = await _ready(_personal())._process_single_email_with_folder(
            "org-1", "owner@acme.com", message, "folder-1")
    else:
        update = await _ready(_team())._process_single_email_with_folder(
            "org-1", "owner@acme.com", message, "folder-1", "Inbox", mailbox_id="mbx-1")
    return update.record.to_arango_record()


class TestOutlookMailAnswers:
    @pytest.mark.parametrize("name", sorted(_ASKED))
    async def test_each_field_of_a_synced_mail_matches_what_the_mail_says(self, name: str) -> None:
        row = _row(await _stored(_message()))
        assert _verdict({"field": name, "in": [_ASKED[name]]}, row) is True
        assert _verdict({"field": name, "missing": True}, row) is False

    @pytest.mark.parametrize("name", sorted(_MISSED))
    async def test_each_field_of_a_synced_mail_misses_what_the_mail_does_not_say(self, name: str) -> None:
        # Every To entry an address, so no recipient may be missing and a recipient not named is a known miss.
        row = _row(await _stored(_message(to_recipients=[_r("ops@bücher.de")])))
        assert _verdict({"field": name, "in": [_MISSED[name]]}, row) is False

    async def test_a_recipient_not_named_on_a_mail_with_an_entry_that_is_no_address_is_unknown(self) -> None:
        row = _row(await _stored(_message()))
        assert row["mail"]["recipientsPartial"] is True
        assert _verdict({"field": "recipient_address", "in": ["nobody@else.example"]}, row) is None

    async def test_what_graph_did_not_return_is_unknown_not_none(self) -> None:
        message = _message(from_=None, to_recipients=None, has_attachments=None, is_draft=None)
        row = _row(await _stored(message))
        for name in ("sender_address", "sender_domain", "recipient_address", "recipient_domain", "has_attachment",
                     "content_state"):
            assert _verdict({"field": name, "in": [_MISSED[name]]}, row) is None, name
            if name != "content_state":  # a shared field: ``missing`` follows its own rule for every record type
                assert _verdict({"field": name, "missing": True}, row) is None, name

    async def test_a_personal_mail_answers_every_field_but_its_thread(self) -> None:
        # The personal sync does not read the mailbox's object id, so the thread key cannot be composed.
        row = _row(await _stored(_message(), personal=True), Connectors.OUTLOOK_INDIVIDUAL)
        assert _verdict({"field": "thread", "in": [_ASKED["thread"]]}, row) is None
        for name in sorted(set(_ASKED) - {"thread"}):
            assert _verdict({"field": name, "in": [_ASKED[name]]}, row) is True, name

    @pytest.mark.parametrize("name", sorted(set(_ASKED) - {"subject"}))
    async def test_a_mail_stored_before_outlook_wrote_the_fields_is_unknown_never_a_miss(
            self, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
        # What an earlier build stored for the same mail: the subject and the raw headers, none of the shared fields.
        monkeypatch.setattr(mail_fields, "MAIL_FIELD_WRITERS", frozenset())
        doc = await _stored(_message())
        assert not set(mail_fields.MAIL_FIELD_PROPERTIES.values()) & set(doc)
        row = _row(doc)
        assert _verdict({"field": name, "in": [_ASKED[name]]}, row) is None
        assert _verdict({"field": name, "in": [_MISSED[name]]}, row) is None
        if name != "content_state":  # a shared field: ``missing`` follows its own rule for every record type
            assert _verdict({"field": name, "missing": True}, row) is None
