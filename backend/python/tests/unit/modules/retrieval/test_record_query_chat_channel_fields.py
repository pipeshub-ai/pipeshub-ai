"""A chat record's channel kind and sharing, read from the record's root record group (its channel).

A record whose channel group was stored before the kind and sharing were is not known, never "not shared"; a record
that is not a chat message is in no channel at all.
"""

from __future__ import annotations

import pytest

from app.modules.retrieval.record_fields import FIELDS, ROW_SECTIONS, Store
from app.modules.retrieval.record_query.evaluate import (
    VALUE_UNKNOWN,
    evaluate_all,
    field_value,
    groups,
    may_be_in_another_group,
    tally,
    unassigned,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _message(key: str, channel: dict | None) -> dict:
    return {"_key": key, "recordName": key, "recordType": "MESSAGE", "connectorName": "SLACK WORKSPACE",
            "recordGroupId": "thread", "createdAt": 1, "updatedAt": 1, "channel": channel,
            "people": [], "organizations": [], "links": []}


def _mail(key: str) -> dict:
    return {"_key": key, "recordName": key, "recordType": "MAIL", "connectorName": "GMAIL", "recordGroupId": "inbox",
            "createdAt": 1, "updatedAt": 1, "people": [], "organizations": [], "links": []}


def test_both_fields_are_chat_values_read_from_the_channel_group() -> None:
    kind, sharing = FIELDS["channel_type"], FIELDS["shared_channel"]
    assert (kind.store, kind.property, kind.record_types) == (Store.CHANNEL, "channelType", frozenset({"MESSAGE"}))
    assert set(kind.values) == {"PUBLIC", "PRIVATE", "DM", "GROUP_DM"}
    assert (sharing.store, sharing.property, set(sharing.values)) == (Store.CHANNEL, "channelSharing", {"EXTERNAL", "ORG", "NONE"})
    assert ROW_SECTIONS[Store.CHANNEL] == "channel"


def test_a_value_matches_the_channel_that_holds_it() -> None:
    dms = q(where=[{"field": "channel_type", "in": ["DM", "GROUP_DM"]}]).where
    assert evaluate_all(dms, _message("a", {"channelType": "DM"})).value is True
    assert evaluate_all(dms, _message("b", {"channelType": "PUBLIC", "channelSharing": "NONE"})).value is False
    outside = q(where=[{"field": "shared_channel", "in": ["external"]}]).where
    assert evaluate_all(outside, _message("c", {"channelType": "PUBLIC", "channelSharing": "EXTERNAL"})).value is True
    assert evaluate_all(outside, _message("d", {"channelType": "PUBLIC", "channelSharing": "NONE"})).value is False


@pytest.mark.parametrize("channel", [None, {}, {"channelType": "PUBLIC"}])
def test_a_channel_stored_before_its_sharing_was_is_not_known_either_way(channel: dict | None) -> None:
    for wanted in (["NONE"], ["EXTERNAL", "ORG"]):
        assert evaluate_all(q(where=[{"field": "shared_channel", "in": wanted}]).where, _message("a", channel)).value is None


def test_a_file_shared_in_a_channel_carries_no_channel_values() -> None:
    # A Slack attachment's root group is its channel, so the store hydrates the channel part on its row too.
    attachment = {**_message("f", {"channelType": "PUBLIC", "channelSharing": "EXTERNAL"}), "recordType": "FILE"}
    assert field_value(attachment, "channel_type") is None
    assert field_value(attachment, "shared_channel") is None
    public_files = q(where=[{"field": "record_type", "in": ["FILE"]}, {"field": "channel_type", "in": ["PUBLIC"]}]).where
    assert evaluate_all(public_files, attachment).value is False
    by_kind = q(group_by={"field": "channel_type"})
    assert groups(by_kind, [attachment]) == []
    assert may_be_in_another_group(by_kind, attachment) is False


def test_a_record_that_is_not_a_chat_message_is_in_no_channel() -> None:
    assert evaluate_all(q(where=[{"field": "channel_type", "in": ["PUBLIC"]}]).where, _mail("m")).value is False
    assert field_value(_mail("m"), "channel_type") is None


def test_a_group_by_sharing_keeps_the_channels_not_known_apart() -> None:
    rows = [_message("a", {"channelSharing": "EXTERNAL"}), _message("b", {"channelSharing": "NONE"}),
            _message("c", {"channelSharing": "NONE"}), _message("d", None)]
    query = q(group_by={"field": "shared_channel"})
    assert {g.label: g.count for g in groups(query, rows)} == {"EXTERNAL": 1, "NONE": 2}
    assert may_be_in_another_group(query, rows[3]) is True
    assert not any(may_be_in_another_group(query, r) for r in rows[:3])
    assert sum(g.count for g in unassigned(query, rows)) == 1, "the record whose sharing is not known is not dropped"


@pytest.mark.parametrize("name", ["channel_type", "shared_channel"])
def test_a_channel_not_read_yet_is_grouped_as_not_known_never_as_none(name: str) -> None:
    rows = [_message("a", {"channelType": "PUBLIC", "channelSharing": "NONE"}), _message("b", None), _message("c", {})]
    lines = [(g.key, g.label, g.count) for g in unassigned(q(group_by={"field": name}), rows)]
    assert lines == [(VALUE_UNKNOWN, f"unknown ({name} not stored)", 2)]


def test_a_count_of_external_channel_messages_says_some_are_not_known() -> None:
    query = q(where=[{"field": "shared_channel", "in": ["EXTERNAL"]}])
    out = tally(query, [_message("a", {"channelSharing": "EXTERNAL"}), _message("b", None)])
    assert [r["_key"] for r in out.matched] == ["a"]
    assert out.unknown, "the record whose sharing is not known is reported as not known"


def test_a_question_on_a_channel_field_scans_chat_messages_only() -> None:
    assert pushdown(q(where=[{"field": "channel_type", "in": ["DM"]}])).get("record_types") == ["MESSAGE"]
    assert pushdown(q(group_by={"field": "shared_channel"})).get("record_types") == ["MESSAGE"]
    # Under an any_of the scan may still match records of other types.
    either = q(where=[{"any_of": [{"field": "channel_type", "in": ["DM"]}, {"field": "status", "in": ["OPEN"]}]}])
    assert pushdown(either).get("record_types") is None
