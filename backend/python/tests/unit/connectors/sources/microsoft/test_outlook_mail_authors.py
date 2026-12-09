"""Outlook mails and attachments name their author: the sender, with the name Graph gives, and
the time the mail was sent. The edges themselves come from record_people."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.email_address import EmailAddress
from msgraph.generated.models.file_attachment import FileAttachment
from msgraph.generated.models.message import Message
from msgraph.generated.models.recipient import Recipient

from app.connectors.core.base.data_processor.record_people import link_record_people
from app.connectors.sources.microsoft.common.outlook_folders import (
    mail_author,
    mail_sender,
    mail_sent_at,
)
from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
from app.connectors.sources.microsoft.outlook_individual.connector import (
    OutlookIndividualConnector,
)
from app.models.entities import SourcePerson
from tests.support.data_store import runs_in_its_transaction

CREATED = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
SENT = datetime(2026, 3, 1, 9, 5, tzinfo=timezone.utc)
RECEIVED = datetime(2026, 3, 1, 9, 6, tzinfo=timezone.utc)


def _from(address: str | None, name: str | None = None) -> Recipient:
    return Recipient(email_address=EmailAddress(address=address, name=name))


def _message(sender: Recipient | None, **dates: datetime | None) -> Message:
    return Message(
        id="msg-1", subject="Quote", change_key="ck", body_preview="hi", web_link="https://outlook/msg-1",
        from_=sender, to_recipients=[], cc_recipients=[], bcc_recipients=[], conversation_id="conv-1",
        internet_message_id="<1@x>", created_date_time=CREATED, last_modified_date_time=RECEIVED,
        **{"sent_date_time": SENT, "received_date_time": RECEIVED, **dates},
    )


def _attachment() -> FileAttachment:
    return FileAttachment(id="att-1", name="quote.pdf", content_type="application/pdf", size=10,
                          last_modified_date_time=SENT)


class TestSender:
    @pytest.mark.parametrize(("sender", "expected"), [
        (_from("maria@acme.com", "Maria Lopez"), '"Maria Lopez" <maria@acme.com>'),
        (_from("john@acme.com", "Doe, John"), '"Doe, John" <john@acme.com>'),
        (_from("q@acme.com", 'Ann "Q" Lee'), '"Ann \\"Q\\" Lee" <q@acme.com>'),
        (_from("maria@acme.com", "maria@acme.com"), "maria@acme.com"),
        (_from("maria@acme.com"), "maria@acme.com"),
        (_from(None, "Maria Lopez"), ""),
        (None, ""),
    ])
    def test_the_sender_keeps_its_name(self, sender: Recipient | None, expected: str) -> None:
        assert mail_sender(sender) == expected

    @pytest.mark.parametrize(("sender", "expected"), [
        (_from("Maria@Acme.com", "Maria Lopez"), SourcePerson(email="maria@acme.com", display_name="Maria Lopez")),
        (_from("john@acme.com", "Doe, John"), SourcePerson(email="john@acme.com", display_name="Doe, John")),
        (_from("maria@acme.com"), SourcePerson(email="maria@acme.com")),
        (_from(None), None),
        (None, None),
    ])
    def test_the_author_is_the_sender(self, sender: Recipient | None, expected: SourcePerson | None) -> None:
        assert mail_author(mail_sender(sender)) == expected

    def test_a_stored_bare_address_still_names_the_author(self) -> None:
        assert mail_author("maria@acme.com") == SourcePerson(email="maria@acme.com")


class TestSentAt:
    def test_sent_time_first(self) -> None:
        assert mail_sent_at(_message(None)) == int(SENT.timestamp() * 1000)

    def test_received_time_when_graph_gives_no_sent_time(self) -> None:
        assert mail_sent_at(_message(None, sent_date_time=None)) == int(RECEIVED.timestamp() * 1000)

    def test_a_draft_has_only_its_creation_time(self) -> None:
        draft = _message(None, sent_date_time=None, received_date_time=None)
        assert mail_sent_at(draft) == int(CREATED.timestamp() * 1000)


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


@pytest.fixture(params=[_team, _personal], ids=["team", "personal"])
def connector(request: pytest.FixtureRequest) -> OutlookConnector | OutlookIndividualConnector:
    c = request.param()
    c.indexing_filters = MagicMock()
    c.indexing_filters.is_enabled = MagicMock(return_value=True)
    c._get_existing_record = AsyncMock(return_value=None)
    return c


class TestRecords:
    async def test_a_mail_names_its_sender_and_was_created_when_sent(self, connector) -> None:
        args = ["org-1", "owner@acme.com", _message(_from("maria@acme.com", "Maria Lopez")), "folder-1"]
        if isinstance(connector, OutlookConnector):
            args.append("Inbox")  # the team connector also takes the folder name
        update = await connector._process_single_email_with_folder(*args)
        assert update.record.from_email == '"Maria Lopez" <maria@acme.com>'
        assert update.record.source_created_at == int(SENT.timestamp() * 1000)

    async def test_an_attachment_is_authored_by_the_mails_sender(self, connector) -> None:
        record = await connector._create_attachment_record(
            "org-1", _attachment(), "msg-1", "folder-1", "mail-node-1", None, "https://outlook/msg-1",
            author=mail_author(mail_sender(_from("maria@acme.com", "Maria Lopez"))),
        )
        assert record.authored_by == SourcePerson(email="maria@acme.com", display_name="Maria Lopez")

    async def test_an_attachment_of_a_mail_with_no_sender_names_no_one(self, connector) -> None:
        record = await connector._create_attachment_record(
            "org-1", _attachment(), "msg-1", "folder-1", "mail-node-1", None, "https://outlook/msg-1",
            author=mail_author(mail_sender(None)),
        )
        assert record.authored_by is None


def _store(members: dict[str, SimpleNamespace]) -> MagicMock:
    store = MagicMock()
    store.get_users_by_emails = AsyncMock(side_effect=lambda emails, **_: {e: members[e] for e in emails if e in members})
    store.get_user_by_source_id = AsyncMock(return_value=None)
    store.get_person_by_email = AsyncMock(return_value=None)
    store.get_person_by_source_key = AsyncMock(return_value=None)
    store.is_transient_error = MagicMock(return_value=False)
    store.upsert_person_by_email = AsyncMock(side_effect=lambda person, **_: f"p-{person.email}")
    store.replace_record_entity_relations = AsyncMock()
    return store


def _edges(store: MagicMock) -> set[tuple[str, str]]:
    return {(e["_to"], e["edgeType"]) for c in store.replace_record_entity_relations.await_args_list for e in c.args[-1]}


async def _records(sender: Recipient | None) -> list:
    """The mail and its attachment as the team connector builds them."""
    c = _team()
    c.indexing_filters = MagicMock()
    c.indexing_filters.is_enabled = MagicMock(return_value=True)
    c._get_existing_record = AsyncMock(return_value=None)
    mail = (await c._process_single_email_with_folder("org-1", "owner@acme.com", _message(sender), "f", "Inbox")).record
    attachment = await c._create_attachment_record(
        "org-1", _attachment(), "msg-1", "f", mail.id, None, mail.weburl, author=mail_author(mail.from_email),
    )
    mail.connector_id = attachment.connector_id = "conn-1"
    return [mail, attachment]


class TestAuthorEdges:
    """Outlook gives a sender only an address and a name: no Entra id, no account type."""

    async def test_a_member_sender_is_linked_as_the_author_of_mail_and_attachment(self) -> None:
        for record in await _records(_from("Maria@Acme.com", "Maria Lopez")):
            store = _store({"maria@acme.com": SimpleNamespace(id="u-maria", org_id="org-1")})
            await link_record_people(record, store, logging.getLogger("t"))
            assert _edges(store) == {("users/u-maria", "AUTHORED_BY")}
            store.upsert_person_by_email.assert_not_awaited()

    async def test_an_outside_sender_gets_a_person_node_with_their_name(self) -> None:
        for record in await _records(_from("eve@partner.com", "Eve Park")):
            store = _store({})
            await link_record_people(record, store, logging.getLogger("t"))
            assert _edges(store) == {("person/p-eve@partner.com", "AUTHORED_BY")}
            (person,) = [c.args[0] for c in store.upsert_person_by_email.await_args_list]
            assert (person.email, person.full_name, person.org_id) == ("eve@partner.com", "Eve Park", "org-1")

    async def test_another_orgs_member_is_never_linked_or_made_a_person_here(self) -> None:
        for record in await _records(_from("ann@other.com", "Ann")):
            store = _store({"ann@other.com": SimpleNamespace(id="u-other", org_id="org-2")})
            await link_record_people(record, store, logging.getLogger("t"))
            assert _edges(store) == set()
            store.upsert_person_by_email.assert_not_awaited()

    async def test_a_mail_with_no_sender_names_no_author(self) -> None:
        for record in await _records(None):
            store = _store({})
            await link_record_people(record, store, logging.getLogger("t"))
            assert _edges(store) == set()
