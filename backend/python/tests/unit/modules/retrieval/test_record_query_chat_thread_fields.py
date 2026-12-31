"""Whether a chat record is part of a thread, read from its message node (``inThread``).

``has_replies`` is not a field: the record that holds a thread's parent in its channel is not saved again when the
thread's first reply comes, so its stored flag can stay false for a parent that has replies.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.modules.retrieval.record_fields import FIELDS, ROW_SECTIONS, Store
from app.modules.retrieval.record_query.evaluate import (
    VALUE_UNKNOWN,
    evaluate_all,
    field_value,
    groups,
    may_be_in_another_group,
    unassigned,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _message(key: str, message: dict | None) -> dict:
    return {"_key": key, "recordName": key, "recordType": "MESSAGE", "connectorName": "SLACK WORKSPACE",
            "recordGroupId": "c", "createdAt": 1, "updatedAt": 1, "message": message,
            "people": [], "organizations": [], "links": []}


def test_in_thread_is_a_chat_flag_read_from_the_message_node() -> None:
    spec = FIELDS["in_thread"]
    assert (spec.store, spec.property, spec.record_types, set(spec.values)) == (
        Store.MESSAGE, "inThread", frozenset({"MESSAGE"}), {"TRUE", "FALSE"})
    assert ROW_SECTIONS[Store.MESSAGE] == "message"


def test_has_replies_is_not_offered() -> None:
    assert "has_replies" not in FIELDS
    with pytest.raises(ValidationError):
        q(where=[{"field": "has_replies", "in": ["TRUE"]}])


def test_the_flag_reads_as_true_or_false_and_matches_either_way() -> None:
    in_thread = q(where=[{"field": "in_thread", "in": ["true"]}]).where
    assert evaluate_all(in_thread, _message("a", {"inThread": True})).value is True
    assert evaluate_all(in_thread, _message("b", {"inThread": False})).value is False
    assert evaluate_all(q(where=[{"field": "in_thread", "in": ["FALSE"]}]).where, _message("b", {"inThread": False})).value is True
    assert field_value(_message("a", {"inThread": True}), "in_thread") == "TRUE"


@pytest.mark.parametrize("message", [None, {}, {"inThread": None}])
def test_a_record_without_the_flag_is_not_known(message: dict | None) -> None:
    for wanted in (["TRUE"], ["FALSE"]):
        assert evaluate_all(q(where=[{"field": "in_thread", "in": wanted}]).where, _message("a", message)).value is None


def test_a_record_that_is_not_a_chat_message_is_in_no_thread() -> None:
    mail = {"_key": "m", "recordType": "MAIL", "people": [], "organizations": [], "links": []}
    assert evaluate_all(q(where=[{"field": "in_thread", "in": ["TRUE"]}]).where, mail).value is False


def test_a_group_by_the_flag_has_a_group_each_and_the_not_known_apart() -> None:
    rows = [_message("a", {"inThread": True}), _message("b", {"inThread": False}), _message("c", None)]
    query = q(group_by={"field": "in_thread"})
    assert {g.label: g.count for g in groups(query, rows)} == {"TRUE": 1, "FALSE": 1}
    assert [may_be_in_another_group(query, r) for r in rows] == [False, False, True]


def test_a_question_on_the_flag_scans_chat_messages_only() -> None:
    assert pushdown(q(where=[{"field": "in_thread", "in": ["TRUE"]}])).get("record_types") == ["MESSAGE"]


def test_a_message_not_read_yet_is_grouped_as_not_known_never_as_none() -> None:
    rows = [_message("a", {"inThread": True}), _message("b", None), _message("c", {})]
    lines = [(g.key, g.label, g.count) for g in unassigned(q(group_by={"field": "in_thread"}), rows)]
    assert lines == [(VALUE_UNKNOWN, "unknown (in_thread not stored)", 2)]
