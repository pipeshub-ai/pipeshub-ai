"""Outlook mails carry the shared mail fields, read from what the delta read already selects, and the store gets
them only once Outlook is listed as a writer."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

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
from tests.support.data_store import runs_in_its_transaction

if TYPE_CHECKING:
    import pytest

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

    async def test_nothing_is_written_while_outlook_is_not_a_writer(self) -> None:
        doc = (await self._record()).to_arango_record()
        assert not set(mail_fields.MAIL_FIELD_PROPERTIES.values()) & set(doc)

    async def test_a_writer_writes_known_values_and_leaves_unknown_out(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mail_fields, "MAIL_FIELD_WRITERS", frozenset({Connectors.OUTLOOK}))
        doc = (await self._record()).to_arango_record()
        assert doc["fromAddress"] == "maria.lopez@acme.com"
        assert doc["mailboxId"] == "mbx-1"
        assert "hasAttachments" not in doc
        assert all(doc[prop] is not None for prop in mail_fields.MAIL_FIELD_PROPERTIES.values() if prop in doc)
