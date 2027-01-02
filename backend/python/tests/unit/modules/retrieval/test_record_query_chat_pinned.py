"""A chat record's ``pinned``, read from its channel's pins (app.models.chat_pins) beside its own range of messages.

TRUE when a pinned message is in the record, FALSE only when the channel's pins were read recently and after the
record's last message, and not known otherwise: a pin moves no message, so no read of the messages can say it.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.models.chat_pins import CHANNEL_PINS_FRESH_MS, pin_entries, pinned_value
from app.modules.retrieval.record_fields import FIELDS, Store
from app.modules.retrieval.record_query.evaluate import (
    evaluate_all,
    field_value,
    groups,
    unassigned,
)
from app.modules.retrieval.record_query.model import RecordQuery
from app.utils.clock import use_clock

if TYPE_CHECKING:
    from collections.abc import Iterator

NOW = 1_767_225_600_000
READ = NOW - 3_600_000  # an hour ago
EARLIER = "1767200000.000100", "1767200090.000200"  # a record well before the read


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def _row(key: str, message: dict | None, channel: dict | None, record_type: str = "MESSAGE") -> dict:
    return {"_key": key, "recordName": key, "recordType": record_type, "connectorName": "SLACK WORKSPACE",
            "recordGroupId": "g", "createdAt": 1, "updatedAt": 1, "message": message, "channel": channel,
            "people": [], "organizations": [], "links": []}


def _channel_record(start: str = EARLIER[0], end: str = EARLIER[1]) -> dict:
    return {"startTs": start, "endTs": end, "inThread": False}


def _thread_record(thread: str, start: str, end: str) -> dict:
    return {"startTs": start, "endTs": end, "inThread": True, "threadId": thread}


def _pins(*entries: str, read_at: int = READ) -> dict:
    return {"pinnedMessages": list(entries), "pinsReadAt": read_at}


@pytest.fixture(autouse=True)
def _clock() -> Iterator[None]:
    with use_clock(lambda: NOW):
        yield


def test_the_field_is_a_chat_flag() -> None:
    spec = FIELDS["pinned"]
    assert (spec.store, spec.record_types, spec.flag, spec.missing_is_unknown) == (
        Store.MESSAGE, frozenset({"MESSAGE"}), True, True)


def test_a_pin_inside_the_channel_record_is_true_and_none_inside_is_false() -> None:
    assert pinned_value(_channel_record(), _pins("1767200050.000000")) == "TRUE"
    assert pinned_value(_channel_record(), _pins(EARLIER[0])) == "TRUE"
    assert pinned_value(_channel_record(), _pins(EARLIER[1])) == "TRUE"
    assert pinned_value(_channel_record(), _pins("1767200090.000201", "1767100000.000000")) == "FALSE"
    assert pinned_value(_channel_record(), _pins()) == "FALSE"


def test_a_microsecond_apart_is_another_message() -> None:
    record = _channel_record("1767200000.000100", "1767200000.000100")
    assert pinned_value(record, _pins("1767200000.000101")) == "FALSE"


def test_a_pinned_reply_marks_its_thread_records_never_the_channel_record_beside_it() -> None:
    reply = "1767200000.000100:1767200050.000000"
    assert pinned_value(_channel_record(), _pins(reply)) == "FALSE"
    assert pinned_value(_thread_record("1767200000.000100", "1767200040.0", "1767200060.0"), _pins(reply)) == "TRUE"
    assert pinned_value(_thread_record("1767100000.000000", "1767200040.0", "1767200060.0"), _pins(reply)) == "FALSE"


def test_a_pinned_thread_start_marks_the_thread_record_that_holds_it() -> None:
    parent = "1767200000.000100"
    assert pinned_value(_thread_record(parent, parent, "1767200060.0"), _pins(parent)) == "TRUE"
    assert pinned_value(_thread_record(parent, "1767200050.0", "1767200060.0"), _pins(parent)) == "FALSE"


def test_a_reply_also_sent_to_the_channel_is_stored_both_ways() -> None:
    message = {"ts": "2.000002", "thread_ts": "1.000001", "subtype": "thread_broadcast"}
    assert pin_entries(message) == ["2.000002", "1.000001:2.000002"]
    assert pin_entries({"ts": "2.000002", "thread_ts": "1.000001"}) == ["1.000001:2.000002"]
    assert pin_entries({"ts": "1.000001", "thread_ts": "1.000001"}) == ["1.000001"]
    assert pin_entries({"ts": "1.000001"}) == ["1.000001"]
    assert pin_entries({}) == []


@pytest.mark.parametrize("channel", [
    None, {}, {"pinnedMessages": []}, {"pinsReadAt": READ},
    _pins(read_at=NOW - CHANNEL_PINS_FRESH_MS - 1),
    {"pinnedMessages": [], "pinsReadAt": float(READ)},
    {"pinnedMessages": [], "pinsReadAt": True},
])
def test_pins_not_read_or_read_too_long_ago_are_not_known(channel: dict | None) -> None:
    assert pinned_value(_channel_record(), channel) is None
    assert pinned_value(_channel_record(), channel and {**channel, "pinnedMessages": ["1767200050.0"]}) in (None, "TRUE")


def test_a_fresh_read_at_the_edge_of_the_window_still_counts() -> None:
    read_at = NOW - CHANNEL_PINS_FRESH_MS
    before = _channel_record(f"{read_at // 1000 - 90}.000000", f"{read_at // 1000 - 1}.000000")
    assert pinned_value(before, _pins(read_at=read_at)) == "FALSE"
    assert pinned_value(before, _pins(read_at=read_at - 1)) is None


def test_a_record_with_a_message_posted_after_the_read_is_not_known_unless_a_pin_is_in_it() -> None:
    after = f"{READ // 1000 + 60}.000000"
    record = _channel_record(EARLIER[0], after)
    assert pinned_value(record, _pins()) is None
    assert pinned_value(record, _pins("1767200050.0")) == "TRUE"


@pytest.mark.parametrize("message", [
    None, {}, {"startTs": EARLIER[0], "endTs": EARLIER[1]},
    {"startTs": None, "endTs": EARLIER[1], "inThread": False},
    {"startTs": "x", "endTs": EARLIER[1], "inThread": False},
])
def test_a_record_saved_without_its_range_or_thread_facts_is_not_known(message: dict | None) -> None:
    assert pinned_value(message, _pins("1767200050.0")) is None


def test_a_channel_burst_of_only_broadcast_replies_matches_as_a_channel_record() -> None:
    # Its messages are all replies, so it is saved inThread with no threadId; a broadcast pin is also stored plain.
    burst = {"startTs": EARLIER[0], "endTs": EARLIER[1], "inThread": True}
    assert pinned_value(burst, _pins("1767200050.0", "1767100000.0:1767200050.0")) == "TRUE"
    assert pinned_value(burst, _pins("1767100000.0:1767200050.0")) == "FALSE"
    assert pinned_value(burst, _pins()) == "FALSE"


def test_entries_that_are_not_entries_are_skipped() -> None:
    assert pinned_value(_channel_record(), _pins("not a ts", "x:1767200050.0", ":")) == "FALSE"


def test_the_record_query_reads_it_and_keeps_not_known_apart() -> None:
    rows = [_row("a", _channel_record(), _pins("1767200050.0")), _row("b", _channel_record(), _pins()),
            _row("c", _channel_record(), None), _row("d", None, _pins())]
    wanted = q(where=[{"field": "pinned", "in": ["TRUE"]}]).where
    assert [evaluate_all(wanted, r).value for r in rows] == [True, False, None, None]
    query = q(group_by={"field": "pinned"})
    assert {g.label: g.count for g in groups(query, rows)} == {"TRUE": 1, "FALSE": 1}
    assert sum(g.count for g in unassigned(query, rows)) == 2


def test_a_record_that_is_not_a_chat_message_is_never_pinned() -> None:
    file_row = _row("f", _channel_record(), _pins("1767200050.0"), record_type="FILE")
    assert field_value(file_row, "pinned") is None
    assert evaluate_all(q(where=[{"field": "pinned", "in": ["TRUE"]}]).where, file_row).value is False


_APP = Path(__file__).resolve().parents[4] / "app"


@pytest.mark.parametrize("provider", [_APP / "services" / "graph_db" / "neo4j" / "neo4j_provider.py",
                                      _APP / "services" / "graph_db" / "arango" / "arango_http_provider.py"],
                         ids=lambda p: p.name)
def test_every_store_builds_the_inputs(provider: Path) -> None:
    text = provider.read_text()
    for key, node in (("pinnedMessages", "cg"), ("pinsReadAt", "cg"), ("startTs", "mg"), ("endTs", "mg"),
                      ("threadId", "mg")):
        assert re.search(rf"\b{key}: {node}\.{key}\b", text), f"{provider.name} builds no {key}"


def test_postgres_builds_the_message_inputs() -> None:
    from app.services.graph_db.postgres.record_query import _TYPED

    assert {k: _TYPED["message"][1].get(k) for k in ("startTs", "endTs", "threadId")} == {
        "startTs": "startTs", "endTs": "endTs", "threadId": "threadId"}
