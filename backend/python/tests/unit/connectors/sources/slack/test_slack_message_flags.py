"""A chat record's flags, decided once for both Slack connectors from the messages it holds: true when any of them has
the thing, false when none has. A record saved before the flags existed holds none of them."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.connectors.sources.slack.common.message_flags import (
    has_attachments,
    has_edits,
    has_links,
    message_flags,
)


@pytest.mark.parametrize(("text", "expected"), [
    ("see <https://example.com/a|the doc>", True),
    ("see <https://example.com/a>", True),
    ("plain <http://example.com>", True),
    ("hi <@U012AB3CD> and <#C123ABC456> <!here> <!subteam^SAZ94GDB8>", False),
    ("mail me <mailto:a@example.com|a@example.com>", False),
    ("on <!date^1392734382^{date_short}^https://example.com|Feb 18>", False),
    ("a bare word example.com is not a link Slack made", False),
    ("", False),
])
def test_a_link_is_a_web_address_and_nothing_else_in_angle_brackets(text: str, expected: bool) -> None:
    assert has_links([{"text": text}]) is expected


def test_any_message_decides_each_flag() -> None:
    messages = [{"text": "one"}, {"text": "<https://x.example>", "edited": {"user": "U1", "ts": "2.0"},
                                 "files": [{"id": "F1", "mode": "hosted"}]}]
    assert (has_links(messages), has_edits(messages), has_attachments(messages)) == (True, True, True)
    assert message_flags([{"text": "one"}]) == {"has_attachments": False, "has_links": False, "has_edits": False}


def test_a_deleted_file_is_no_attachment() -> None:
    assert has_attachments([{"files": [{"id": "F1", "mode": "tombstone"}]}]) is False
    assert has_attachments([{"files": []}, {}]) is False


def test_every_message_record_both_connectors_build_carries_the_flags() -> None:
    root = Path(__file__).resolve().parents[5] / "app" / "connectors" / "sources" / "slack"
    for name in ("team", "individual"):
        text = (root / name / "connector.py").read_text(encoding="utf-8")
        built = len(re.findall(r"\bMessageRecord\(", text))
        assert built and len(re.findall(r"\*\*message_flags\(", text)) == built, name


def test_the_record_document_holds_the_flags_only_when_decided() -> None:
    from app.config.constants.arangodb import Connectors, OriginTypes
    from app.models.entities import MessageRecord, RecordType
    base = {"record_name": "m", "record_type": RecordType.MESSAGE, "external_record_id": "e", "version": 1,
            "origin": OriginTypes.CONNECTOR, "connector_name": Connectors.SLACK_WORKSPACE, "connector_id": "c"}
    said = MessageRecord(**base, **message_flags([{"text": "x"}])).to_arango_record()
    assert (said["hasAttachments"], said["hasLinks"], said["hasEdits"]) == (False, False, False)
    unsaid = MessageRecord(**base).to_arango_record()
    # Never a null: every store merges a record update, so a writer that did not decide them keeps what was stored.
    assert not {"hasAttachments", "hasLinks", "hasEdits"} & set(unsaid)


_RICH_LINK = {"type": "rich_text", "elements": [{"type": "rich_text_list", "elements": [
    {"type": "rich_text_section", "elements": [{"type": "link", "url": "https://example.com/a", "text": "a"}]}]}]}


@pytest.mark.parametrize("message", [
    # An app's message can carry its link only in blocks (a rich_text link element, at any depth, or mrkdwn text).
    {"text": "", "blocks": [_RICH_LINK]},
    {"text": "see below", "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "<https://example.com|x>"}}]},
    # Or only in a legacy attachment: its title link, or a web address in its text.
    {"text": "", "attachments": [{"title": "Build 7", "title_link": "https://ci.example.com/7"}]},
    {"text": "", "attachments": [{"text": "log at <https://ci.example.com/7/log>"}]},
    # An attachment's own layout blocks and its field values, read as the message's are.
    {"text": "", "attachments": [{"blocks": [_RICH_LINK]}]},
    {"text": "", "attachments": [{"fields": [{"title": "Log", "value": "<https://ci.example.com/7/log|log>"}]}]},
])
def test_a_link_held_in_blocks_or_a_legacy_attachment_counts(message: dict) -> None:
    assert has_links([message]) is True


@pytest.mark.parametrize("message", [
    {"text": "hi", "blocks": [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
        {"type": "user", "user_id": "U1"}, {"type": "text", "text": "example.com"}]}]}]},
    {"text": "", "attachments": [{"title": "no link", "text": "<@U1> and <mailto:a@example.com|a>"}]},
    {"text": "", "blocks": [{"type": "section", "text": {"type": "plain_text", "text": "https://example.com"}}]},
    {"text": "", "attachments": [{"blocks": [{"type": "section", "text": {"type": "plain_text", "text": "https://example.com"}}],
                                  "fields": [{"title": "https://example.com", "value": "<@U1>"}, "not a field"]}]},
])
def test_blocks_and_attachments_without_a_web_address_hold_no_link(message: dict) -> None:
    assert has_links([message]) is False


def test_a_file_deleted_in_place_changes_the_revision_and_a_live_one_keeps_it() -> None:
    import hashlib
    import json

    from app.connectors.sources.slack.team.connector import SlackConnector

    live = {"ts": "1.0", "user": "U1", "text": "see file", "files": [{"id": "F1", "mode": "hosted"}]}
    gone = {**live, "files": [{"id": "F1", "mode": "tombstone"}]}
    # A record stored before tombstones were marked keeps its revision, so it is not indexed again.
    before = [{"ts": "1.0", "user": "U1", "text": "see file", "edited": None, "reply_count": None, "reactions": [],
               "files": ["F1"]}]
    assert SlackConnector._content_revision([live]) == hashlib.sha256(
        json.dumps(before, sort_keys=True).encode()).hexdigest()
    # Slack keeps a deleted file's id on its message; the reconcile compares revisions, so has_file must move it.
    assert SlackConnector._content_revision([gone]) != SlackConnector._content_revision([live])
    assert has_attachments([gone]) is False


def test_a_file_marked_tombstoned_is_no_attachment() -> None:
    assert has_attachments([{"files": [{"id": "F1", "is_tombstoned": True}]}]) is False
    assert has_attachments([{"files": [{"id": "F1", "is_tombstoned": False}]}]) is True


def test_a_file_marked_tombstoned_changes_the_revision() -> None:
    from app.connectors.sources.slack.team.connector import SlackConnector

    live = {"ts": "1.0", "user": "U1", "text": "see file", "files": [{"id": "F1", "mode": "hosted"}]}
    flagged = {**live, "files": [{"id": "F1", "mode": "hosted", "is_tombstoned": True}]}
    # The reconcile rewrites a record only when its revision moves, so a flag-only tombstone must move it.
    assert SlackConnector._content_revision([flagged]) != SlackConnector._content_revision([live])
    assert SlackConnector._content_revision([{**live, "files": [{"id": "F1", "is_tombstoned": False}]}]) == (
        SlackConnector._content_revision([live]))
