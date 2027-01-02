"""Gmail mails carry the shared mail fields, read from the ``full`` message the sync already fetches; both Gmail
connectors are listed as writers, so the store gets them and the record query answers each one from them."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors
from app.models import mail_fields
from app.modules.retrieval.record_query.evaluate import evaluate_all
from app.modules.retrieval.record_query.model import RecordQuery
from app.services.graph_db.postgres import record_query as pg_record_query

MAILBOX_ID = "1029384756"
OWNER = "owner@acme.com"
HEADERS = [
    ("Subject", "Quote"),
    ("From", '"Lopez, Maria" <Maria.Lopez@Acme.COM>'),
    ("To", '"Ops, Team" <Ops@Bücher.de>, ops@bücher.de'),
    ("Cc", "pat@partner.example"),
    ("Bcc", "hidden@acme.com"),
    ("Message-ID", "<1@x>"),
]


def _message(headers: list[tuple[str, str]] | None = None, **overrides: object) -> dict[str, Any]:
    payload = {
        "mimeType": "multipart/mixed", "filename": "", "body": {},
        "headers": [{"name": n, "value": v} for n, v in (HEADERS if headers is None else headers)],
        "parts": [
            {"mimeType": "text/plain", "filename": "", "headers": [], "body": {"data": "aGk"}},
            {"mimeType": "application/pdf", "filename": "quote.pdf", "body": {"attachmentId": "a1", "size": 10},
             "headers": [{"name": "Content-Disposition", "value": 'attachment; filename="quote.pdf"'}]},
        ],
    }
    message = {"id": "msg-1", "threadId": "thread-1", "labelIds": ["INBOX"], "internalDate": "1767225600000",
               "payload": payload}
    message.update(overrides)
    return message


def _provider() -> MagicMock:
    tx = AsyncMock()
    tx.get_record_by_external_id = AsyncMock(return_value=None)
    provider = MagicMock()

    @asynccontextmanager
    async def _transaction():  # noqa: ANN202
        yield tx

    provider.transaction = _transaction
    return provider


def _processor() -> MagicMock:
    processor = MagicMock()
    processor.org_id = "org-1"
    return processor


def _team():  # noqa: ANN202
    with patch("app.connectors.sources.google.gmail.team.connector.GoogleClient"), \
            patch("app.connectors.sources.google.gmail.team.connector.SyncPoint"):
        from app.connectors.sources.google.gmail.team.connector import (
            GoogleGmailTeamConnector,
        )

        conn = GoogleGmailTeamConnector(
            logger=logging.getLogger("t"), data_entities_processor=_processor(), data_store_provider=_provider(),
            config_service=AsyncMock(), connector_id="gmail-team-1", scope="team", created_by="u-1",
        )
    conn.connector_name = Connectors.GOOGLE_MAIL_WORKSPACE
    conn._get_existing_record = AsyncMock(return_value=None)
    conn._mailbox_external_group_id = AsyncMock(return_value=f"{OWNER}:INBOX")
    conn._google_user_id_by_email = {OWNER: MAILBOX_ID}
    return conn


def _personal():  # noqa: ANN202
    with patch("app.connectors.sources.google.gmail.individual.connector.GmailIndividualApp"):
        from app.connectors.sources.google.gmail.individual.connector import (
            GoogleGmailIndividualConnector,
        )

        conn = GoogleGmailIndividualConnector(
            logger=logging.getLogger("t"), data_entities_processor=_processor(), data_store_provider=_provider(),
            config_service=AsyncMock(), connector_id="gmail-ind-1", scope="personal", created_by="u-1",
        )
    conn.connector_name = Connectors.GOOGLE_MAIL
    conn._get_existing_record = AsyncMock(return_value=None)
    return conn


async def _stored(message: dict[str, Any], *, personal: bool = False) -> dict[str, Any]:
    conn = _personal() if personal else _team()
    update = await conn._process_gmail_message(OWNER, message, message["threadId"])
    assert update is not None and update.record is not None
    return update.record.to_arango_record()


class TestConnectors:
    async def test_the_team_connector_names_the_mailbox_by_its_directory_id(self) -> None:
        doc = await _stored(_message())
        assert doc["mailboxId"] == MAILBOX_ID
        assert doc["fromAddress"] == "maria.lopez@acme.com" and doc["fromDomain"] == "acme.com"
        assert doc["toAddresses"] == ["ops@xn--bcher-kva.de"] and doc["ccAddresses"] == ["pat@partner.example"]
        assert doc["recipientDomains"] == ["xn--bcher-kva.de", "partner.example"]
        assert doc["recipientsPartial"] is False
        assert doc["hasAttachments"] is True and doc["isDraft"] is False
        assert doc["receivedAtTimestamp"] == 1767225600000

    async def test_the_personal_connector_leaves_the_mailbox_unknown(self) -> None:
        doc = await _stored(_message(), personal=True)
        assert "mailboxId" not in doc
        assert doc["fromAddress"] == "maria.lopez@acme.com"

    async def test_bcc_on_the_senders_copy_is_in_no_shared_field(self) -> None:
        doc = await _stored(_message(labelIds=["SENT"]))
        assert not [p for p in mail_fields.MAIL_FIELD_PROPERTIES.values() if "hidden@acme.com" in repr(doc.get(p))]

    async def test_a_value_gmail_did_not_give_is_left_out_never_null(self) -> None:
        doc = await _stored(_message([("From", "not an address"), ("To", "garbage")], labelIds=None))
        for prop in ("fromAddress", "fromDomain", "toAddresses", "recipientDomains", "isDraft"):
            assert prop not in doc, prop
        assert doc["ccAddresses"] == [] and doc["recipientsPartial"] is True
        assert all(doc[p] is not None for p in mail_fields.MAIL_FIELD_PROPERTIES.values() if p in doc)


# ---------------------------------------------------------------- what the record query answers from what is written

_ROW_MAIL_PROPERTIES = tuple(pg_record_query._TYPED["mail"][1])
# A value each field matches on the stored ``_message()``, written as a question may write it.
_ASKED = {
    "subject": "quote", "sender_address": "Maria <Maria.Lopez@ACME.com>", "sender_domain": "ACME.com",
    "recipient_address": "pat@partner.example", "recipient_domain": "xn--bcher-kva.de", "has_attachment": "true",
    "thread": f"{MAILBOX_ID}:thread-1", "content_state": "current",
}
# A value each field does not match on that mail.
_MISSED = {
    "subject": "Invoice", "sender_address": "someone@else.example", "sender_domain": "else.example",
    "recipient_address": "nobody@else.example", "recipient_domain": "else.example", "has_attachment": "false",
    "thread": f"{MAILBOX_ID}:thread-2", "content_state": "draft",
}


def _row(doc: dict[str, Any], connector: Connectors = Connectors.GOOGLE_MAIL_WORKSPACE) -> dict[str, Any]:
    """The record query row a store returns for a stored Gmail mail."""
    return {"_key": "r1", "recordName": "Quote", "recordType": "MAIL", "connectorName": connector.value, "createdAt": 0,
            "updatedAt": 0, "ticket": None, "project": None, "deal": None, "people": [], "organizations": [],
            "links": [], "mail": {p: doc[p] for p in _ROW_MAIL_PROPERTIES if p in doc}}


def _verdict(cond: dict[str, Any], row: dict[str, Any]) -> bool | None:
    return evaluate_all(RecordQuery.model_validate({"where": [cond]}).where, row).value


class TestGmailMailAnswers:
    @pytest.mark.parametrize("name", sorted(_ASKED))
    async def test_each_field_of_a_synced_mail_matches_what_the_mail_says(self, name: str) -> None:
        row = _row(await _stored(_message()))
        assert _verdict({"field": name, "in": [_ASKED[name]]}, row) is True
        assert _verdict({"field": name, "missing": True}, row) is False

    @pytest.mark.parametrize("name", sorted(_MISSED))
    async def test_each_field_of_a_synced_mail_misses_what_the_mail_does_not_say(self, name: str) -> None:
        row = _row(await _stored(_message()))
        assert _verdict({"field": name, "in": [_MISSED[name]]}, row) is False

    async def test_a_recipient_not_named_on_a_mail_with_an_entry_that_is_no_address_is_unknown(self) -> None:
        headers = [h for h in HEADERS if h[0] != "To"] + [("To", "ops@bücher.de, Ops Team")]
        row = _row(await _stored(_message(headers)))
        assert row["mail"]["recipientsPartial"] is True
        assert _verdict({"field": "recipient_address", "in": ["ops@xn--bcher-kva.de"]}, row) is True
        assert _verdict({"field": "recipient_address", "in": ["nobody@else.example"]}, row) is None

    async def test_a_sender_that_cannot_be_read_is_unknown_not_none(self) -> None:
        headers = [h for h in HEADERS if h[0] != "From"] + [("From", "Maria Lopez")]
        row = _row(await _stored(_message(headers)))
        for name in ("sender_address", "sender_domain"):
            assert _verdict({"field": name, "in": [_MISSED[name]]}, row) is None, name
            assert _verdict({"field": name, "missing": True}, row) is None, name

    async def test_a_personal_mail_answers_every_field_but_its_thread(self) -> None:
        # The personal sync reads no immutable id of the mailbox, so the thread key cannot be composed.
        row = _row(await _stored(_message(), personal=True), Connectors.GOOGLE_MAIL)
        assert _verdict({"field": "thread", "in": [_ASKED["thread"]]}, row) is None
        for name in sorted(set(_ASKED) - {"thread"}):
            assert _verdict({"field": name, "in": [_ASKED[name]]}, row) is True, name

    @pytest.mark.parametrize("name", sorted(set(_ASKED) - {"subject"}))
    async def test_a_mail_stored_before_gmail_wrote_the_fields_is_unknown_never_a_miss(
            self, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
        # What an earlier build stored for the same mail: the subject, thread id and raw headers, none of the fields.
        with monkeypatch.context() as scoped:
            scoped.setattr(mail_fields, "MAIL_FIELD_WRITERS", frozenset({Connectors.OUTLOOK, Connectors.OUTLOOK_INDIVIDUAL}))
            doc = await _stored(_message())
        assert not set(mail_fields.MAIL_FIELD_PROPERTIES.values()) & set(doc)
        row = _row(doc)
        assert _verdict({"field": name, "in": [_ASKED[name]]}, row) is None
        assert _verdict({"field": name, "in": [_MISSED[name]]}, row) is None
        assert _verdict({"field": name, "missing": True}, row) is None
        assert _verdict({"field": name, "missing": False}, row) is None
