"""Each sync reads a bounded share of the channels' pins, oldest read first, and writes them to the channel groups.

A read that cannot be made leaves a channel as it was: nothing is ever written as "no pins" that was not read as none.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import pytest

from app.connectors.sources.slack.common.pins import (
    NEVER_FRESH,
    PINS_SYNC_POINT_KEY,
    channels_due,
    read_channel_pins,
    stored_pins,
)
from app.models.chat_pins import (
    CHANNEL_PINS_PROPERTY,
    CHANNEL_PINS_READ_AT_PROPERTY,
    CHANNEL_PINS_STORED_MAX,
)
from app.utils.clock import use_clock

NOW = 1_767_225_600_000
GROUPS = {"C1": "g1", "C2": "g2", "C3": "g3"}


@dataclass
class Resp:
    success: bool
    data: dict[str, Any] | None = None
    error: str | None = None
    status_code: int | None = None


def _item(ts: str, thread_ts: str | None = None, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    message = {"ts": ts, **({"thread_ts": thread_ts} if thread_ts else {}), **extra}
    return {"type": "message", "channel": "C1", "created": 1, "message": message}


class SyncPoints:
    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data, self.writes = data, []

    async def read_sync_point(self, key: str) -> dict[str, Any] | None:
        assert key == PINS_SYNC_POINT_KEY
        return self.data

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        assert key == PINS_SYNC_POINT_KEY
        self.data = data
        self.writes.append(data)


async def _run(answers: dict[str, Resp | None], points: SyncPoints, *, limit: int = 10) -> tuple[list[dict], list[str]]:
    written: list[dict] = []
    asked: list[str] = []

    async def pins_list(cid: str) -> Resp | None:
        asked.append(cid)
        return answers[cid]

    async def write(nodes: list[dict[str, Any]]) -> None:
        written.extend(nodes)

    with use_clock(lambda: NOW):
        await read_channel_pins(GROUPS, pins_list=pins_list, write=write, sync_point=points,
                                logger=logging.getLogger("t"), connector_id="c", limit=limit)
    return written, asked


def test_channels_never_read_come_first_then_the_oldest_read() -> None:
    assert channels_due(GROUPS, {"C1": 5, "C2": 3}) == ["C3", "C2", "C1"]
    assert channels_due(GROUPS, {"C1": 5, "C2": 3, "C3": 9}, limit=2) == ["C2", "C1"]
    assert channels_due(GROUPS, {"C1": "x", "C2": True}) == ["C1", "C2", "C3"]


def test_the_stored_pair_keeps_each_message_once_and_skips_other_items() -> None:
    items = [_item("1.0"), _item("2.0", "1.0"), _item("3.0", "1.0", subtype="thread_broadcast"), _item("1.0"),
             {"type": "file", "file": {"id": "F1"}}, "junk"]
    assert stored_pins(items, NOW) == {CHANNEL_PINS_PROPERTY: ["1.0", "1.0:2.0", "3.0", "1.0:3.0"],
                                       CHANNEL_PINS_READ_AT_PROPERTY: NOW}
    assert stored_pins([], NOW) == {CHANNEL_PINS_PROPERTY: [], CHANNEL_PINS_READ_AT_PROPERTY: NOW}


def test_more_pins_than_the_bound_store_a_read_never_fresh() -> None:
    items = [_item(f"{n}.0") for n in range(CHANNEL_PINS_STORED_MAX + 1)]
    assert stored_pins(items, NOW) == {CHANNEL_PINS_PROPERTY: [], CHANNEL_PINS_READ_AT_PROPERTY: NEVER_FRESH}


async def test_each_channel_read_is_written_to_its_group_and_its_read_time_kept() -> None:
    points = SyncPoints({"read": {"C1": 7, "gone": 1}})
    written, asked = await _run({"C1": Resp(True, {"items": [_item("1.0")]}), "C2": Resp(True, {"items": []}),
                                 "C3": Resp(True, {})}, points)
    assert asked == ["C2", "C3", "C1"]
    assert written == [{"id": "g2", CHANNEL_PINS_PROPERTY: [], CHANNEL_PINS_READ_AT_PROPERTY: NOW},
                       {"id": "g3", CHANNEL_PINS_PROPERTY: [], CHANNEL_PINS_READ_AT_PROPERTY: NOW},
                       {"id": "g1", CHANNEL_PINS_PROPERTY: ["1.0"], CHANNEL_PINS_READ_AT_PROPERTY: NOW}]
    assert points.data == {"read": {"C1": NOW, "C2": NOW, "C3": NOW}}, "a channel no longer listed is dropped"


@pytest.mark.parametrize("stop", [Resp(False, error="missing_scope"), Resp(False, error="not_allowed_token_type"),
                                  Resp(False, error="ratelimited", status_code=429)])
async def test_a_missing_scope_or_a_rate_limit_ends_the_pass_and_writes_nothing_for_it(stop: Resp) -> None:
    points = SyncPoints()
    written, asked = await _run({"C1": stop, "C2": Resp(True, {"items": []}), "C3": Resp(True, {"items": []})}, points)
    assert asked == ["C1"] and written == [] and points.writes == []


async def test_a_channel_slack_will_not_answer_for_is_left_for_the_next_sync() -> None:
    points = SyncPoints()
    written, asked = await _run({"C1": Resp(False, error="channel_not_found"), "C2": None,
                                 "C3": Resp(True, {"items": []})}, points)
    assert asked == ["C1", "C2", "C3"]
    assert [n["id"] for n in written] == ["g3"]
    assert points.data == {"read": {"C3": NOW}}, "an unread channel stays first in line"


async def test_the_pass_reads_at_most_its_share() -> None:
    answers = {c: Resp(True, {"items": []}) for c in GROUPS}
    _, asked = await _run(answers, SyncPoints(), limit=2)
    assert asked == ["C1", "C2"]
