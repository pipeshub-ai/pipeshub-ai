"""Who posted a Slack message, decided by one function for the authors, the bot-message filter and the record's writer
fields, and the fields a record stores from it."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.connectors.sources.slack.common.people import message_authors
from app.connectors.sources.slack.common.writers import (
    app_key,
    app_posted,
    message_app_fields,
)
from app.schema.arango.documents import MESSAGE_APPS_STORED_MAX

TYPED = {"ts": "1.0", "user": "U1", "text": "hi"}
BOT = {"ts": "2.0", "subtype": "bot_message", "bot_id": "B1", "app_id": "A1",
       "bot_profile": {"id": "B1", "app_id": "A1", "name": "Deploy Bot"}, "text": "deployed"}
# Posted through an app with a person's token: the person's user id, the app's bot id.
USER_TOKEN_APP = {"ts": "3.0", "user": "U2", "bot_id": "B3", "app_id": "A3", "bot_profile": {"name": "Polls"}, "text": "vote"}
# An incoming webhook: no user, no profile, and a username any post may set, here a person's name.
WEBHOOK = {"ts": "4.0", "subtype": "bot_message", "bot_id": "B4", "username": "Alex Example", "text": "alert"}
SLACKBOT = {"ts": "5.0", "user": "USLACKBOT", "text": "reminder"}
SYSTEM = {"ts": "6.0", "subtype": "channel_topic", "text": "set the topic"}


@pytest.mark.parametrize(("message", "expected"), [
    (TYPED, False), (BOT, True), (USER_TOKEN_APP, True), (WEBHOOK, True), (SLACKBOT, True), (SYSTEM, False),
    ({"ts": "8.0", "user": "U1", "bot_profile": {"name": "x"}}, True),
    # A user id is opaque: its first letter says nothing about who posted.
    ({"ts": "7.0", "user": "B9"}, False),
])
def test_one_definition_of_an_app_posted_message(message: dict, expected: bool) -> None:
    assert app_posted(message) is expected


def test_the_key_is_the_app_then_the_bot_and_never_the_username() -> None:
    assert app_key(BOT) == "A1"
    assert app_key({"bot_id": "B1", "bot_profile": {"app_id": "A7"}}) == "A7"
    assert app_key(WEBHOOK) == "B4"
    assert app_key({"bot_profile": {"id": "B5"}}) == "B5"
    assert app_key(SLACKBOT) is None


@pytest.mark.parametrize(("messages", "expected"), [
    ([TYPED], ("HUMAN", [], [])),
    ([BOT], ("APP", ["A1"], ["Deploy Bot"])),
    ([TYPED, BOT, USER_TOKEN_APP], ("MIXED", ["A1", "A3"], ["Deploy Bot", "Polls"])),
    # The username names no app: the label is empty, shown as an unnamed app.
    ([WEBHOOK], ("APP", ["B4"], [""])),
    # An app message that names no app: the kind is known, the apps are not.
    ([TYPED, SLACKBOT], ("MIXED", None, None)),
    ([SYSTEM], (None, None, None)),
    ([SYSTEM, TYPED], ("HUMAN", [], [])),
])
def test_a_record_says_who_posted_it(messages: list[dict], expected: tuple) -> None:
    out = message_app_fields(messages)
    assert (out["writer_kind"], out["app_ids"], out["app_names"]) == expected


def test_an_app_keeps_one_key_and_its_newest_name() -> None:
    renamed = {**BOT, "ts": "9.0", "bot_profile": {"id": "B1", "app_id": "A1", "name": "Release Bot"}}
    assert message_app_fields([BOT, renamed])["app_names"] == ["Release Bot"]
    assert message_app_fields([BOT, {**BOT, "bot_profile": {"app_id": "A1"}}])["app_names"] == ["Deploy Bot"]


def test_more_apps_than_the_bound_leave_the_apps_unknown() -> None:
    many = [{"ts": f"{i}.0", "bot_id": f"B{i}", "bot_profile": {"name": f"app {i}"}} for i in range(MESSAGE_APPS_STORED_MAX + 1)]
    assert message_app_fields(many) == {"writer_kind": "APP", "app_ids": None, "app_names": None, "writers_read": True}
    assert len(message_app_fields(many[:-1])["app_ids"]) == MESSAGE_APPS_STORED_MAX


def test_the_authors_read_the_same_definition() -> None:
    authors = message_authors([USER_TOKEN_APP, {**TYPED, "user": "U3"}], {}, {})
    assert [(a.source_id, a.is_service_account) for a in authors] == [("U2", True), ("U3", False)]


def test_every_message_record_both_connectors_build_says_who_posted_it() -> None:
    root = Path(__file__).resolve().parents[5] / "app" / "connectors" / "sources" / "slack"
    for name in ("team", "individual"):
        text = (root / name / "connector.py").read_text(encoding="utf-8")
        built = len(re.findall(r"\bMessageRecord\(", text))
        assert built and len(re.findall(r"\*\*message_app_fields\(", text)) == built, name
        # A loaded record saved again from the messages read now (an edit in a burst) takes who posted from that read.
        rebuilt = len(re.findall(r"\w+\.related_external_records = self\._related_for_messages\(", text))
        assert rebuilt and len(re.findall(r"\bset_message_app_fields\(", text)) == rebuilt, name
        # The bot-message filter and the writer fields cannot disagree: there is no second definition.
        assert "_is_bot_message" not in text and 'md.get("bot_id")' not in text, name


def test_the_record_document_holds_the_fields_only_when_read() -> None:
    from app.config.constants.arangodb import Connectors, OriginTypes
    from app.models.entities import MessageRecord, RecordType
    base = {"record_name": "m", "record_type": RecordType.MESSAGE, "external_record_id": "e", "version": 1,
            "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.SLACK_WORKSPACE, "connector_id": "c"}
    said = MessageRecord(**base, **message_app_fields([TYPED, BOT])).to_arango_record()
    assert (said["writerKind"], said["appIds"], said["appNames"]) == ("MIXED", ["A1"], ["Deploy Bot"])
    unsaid = MessageRecord(**base).to_arango_record()
    assert not {"writerKind", "appIds", "appNames"} & set(unsaid)


@pytest.mark.parametrize("messages", [[SLACKBOT], [TYPED, BOT, SLACKBOT], [SYSTEM]])
def test_a_save_that_read_the_messages_writes_null_where_it_cannot_tell(messages: list[dict]) -> None:
    """Null, not left out: every store merges a re-saved record's document, so a left-out key kept the apps an earlier
    save stored, and a posting_app answer read them as the record's whole list."""
    from app.config.constants.arangodb import Connectors, OriginTypes
    from app.models.entities import MessageRecord, RecordType
    base = {"record_name": "m", "record_type": RecordType.MESSAGE, "external_record_id": "e", "version": 1,
            "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.SLACK_WORKSPACE, "connector_id": "c"}
    doc = MessageRecord(**base, **message_app_fields(messages)).to_arango_record()
    assert doc["appIds"] is None and doc["appNames"] is None
    assert doc["writerKind"] == message_app_fields(messages)["writer_kind"]
