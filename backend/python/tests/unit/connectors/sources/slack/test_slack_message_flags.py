"""A chat record's flags, decided once for both Slack connectors from the messages it holds: true when any of them has
the thing, false when none has. A record saved before the flags existed holds none of them."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.connectors.sources.slack.common.message_flags import has_attachments, has_edits, has_links, message_flags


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
