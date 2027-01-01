"""A chat record's flags: has_file, has_link and edited, read from its message node.

A record saved before the flags existed is not known for them, except that one with an attached file has an attachment.
"""

from __future__ import annotations

import pytest

from app.modules.retrieval.record_fields import FIELDS, Store
from app.modules.retrieval.record_query.evaluate import (
    VALUE_UNKNOWN,
    evaluate_all,
    field_value,
    unassigned,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown

FLAGS = {"has_file": "hasAttachments", "has_link": "hasLinks", "edited": "hasEdits"}


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _message(message: dict | None, *, attached: bool | None = None) -> dict:
    row = {"_key": "m", "recordName": "m", "recordType": "MESSAGE", "connectorName": "SLACK WORKSPACE", "recordGroupId": "c",
           "createdAt": 1, "updatedAt": 1, "message": message, "people": [], "organizations": [], "links": []}
    if attached is not None:
        row["attachedFile"] = attached
    return row


@pytest.mark.parametrize(("name", "prop"), FLAGS.items())
def test_each_flag_is_a_chat_flag_of_the_message_node(name: str, prop: str) -> None:
    spec = FIELDS[name]
    assert (spec.store, spec.property, spec.record_types, spec.flag) == (Store.MESSAGE, prop, frozenset({"MESSAGE"}), True)
    yes = q(where=[{"field": name, "in": ["TRUE"]}]).where
    assert evaluate_all(yes, _message({prop: True})).value is True
    assert evaluate_all(yes, _message({prop: False})).value is False
    assert evaluate_all(yes, _message({"isReply": False})).value is None, "saved before the flag existed: not known"
    assert pushdown(q(where=[{"field": name, "in": ["TRUE"]}])).get("record_types") == ["MESSAGE"]


def test_an_older_record_with_an_attached_file_has_an_attachment() -> None:
    assert field_value(_message({"isReply": False}, attached=True), "has_file") == "TRUE"
    # No attached file says nothing of an older record: its files may not have been stored.
    assert field_value(_message({"isReply": False}, attached=False), "has_file") is None
    # The flag a newer writer stored wins.
    assert field_value(_message({"hasAttachments": False}, attached=True), "has_file") == "FALSE"


def test_a_mail_with_an_attached_file_never_matches_the_chat_file_flag() -> None:
    mail = {**_message(None, attached=True), "recordType": "MAIL", "connectorName": "GMAIL"}
    assert field_value(mail, "has_file") is None
    # Naming the type keeps the query off the chat-only narrowing, so the row's own type must decide.
    query = q(where=[{"field": "record_type", "in": ["MAIL"]}, {"field": "has_file", "in": ["TRUE"]}])
    assert evaluate_all(query.where, mail).value is False
    # The chat record's fallback stays.
    chat = q(where=[{"field": "record_type", "in": ["MESSAGE"]}, {"field": "has_file", "in": ["TRUE"]}])
    assert evaluate_all(chat.where, {**mail, "recordType": "MESSAGE", "connectorName": "SLACK WORKSPACE"}).value is True


def test_the_stored_edited_flag_is_not_offered() -> None:
    assert "is_edited" not in FIELDS


@pytest.mark.parametrize("name", FLAGS)
def test_a_record_saved_before_its_flags_is_grouped_as_not_known_never_as_none(name: str) -> None:
    rows = [{**_message({FLAGS[name]: True}), "_key": "a"}, {**_message(None), "_key": "b"}, {**_message({}), "_key": "c"}]
    lines = [(g.key, g.label, g.count) for g in unassigned(q(group_by={"field": name}), rows)]
    assert lines == [(VALUE_UNKNOWN, f"unknown ({name} not stored)", 2)]
