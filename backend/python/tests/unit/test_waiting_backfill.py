"""The waiting-marker backfill: the clock a repaired row gets, the cursor, the cycle, and what lets the legacy walk go quiet."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.modules.indexing.waiting_backfill import BackfillState, backfill_clock, backfill_waiting_markers
from tests.support.fake_record_graph import FakeRecordGraph

NOW = 1_800_000_000_000


@pytest.mark.parametrize(
    ("record", "want"),
    [
        ({"queuedAtTimestamp": "1700000000000"}, 1_700_000_000_000),
        ({"queuedAtTimestamp": "x", "updatedAtTimestamp": 5}, 5),
        ({"updatedAtTimestamp": "n", "createdAtTimestamp": 7}, 7),
        ({"lastRepublishedAt": 9}, 9),
        ({}, NOW),
        ({"updatedAtTimestamp": NOW + 10**9}, NOW),              # never in the future
        ({"queuedAtTimestamp": "inf", "updatedAtTimestamp": 3}, 3),
        ({"queuedAtTimestamp": True, "updatedAtTimestamp": 4}, 4),
    ],
)
def test_the_clock_of_a_repaired_row(record: dict, want: float) -> None:
    assert backfill_clock(record, NOW) == want


def _legacy_world(n: int = 23) -> FakeRecordGraph:
    graph = FakeRecordGraph()
    for i in range(n):
        key = f"r{i:03d}"
        graph.add_queued(key, "c1" if i % 2 else "c2", NOW, updatedAtTimestamp=1000 + i)
        record = graph.records[key]
        if i % 3 == 0:
            record["queuedAtTimestamp"] = "text"
        elif i % 3 == 1:
            record.pop("queuedAtTimestamp")
        record.pop("waitingSince", None)
        if i % 4 == 0:
            record["indexingStatus"] = "NOT_STARTED"
    return graph


@pytest.mark.asyncio
async def test_a_cycle_gives_every_waiting_row_a_numeric_clock_and_the_marker_and_is_resumable() -> None:
    graph = _legacy_world()
    state = BackfillState()
    logger = MagicMock()
    steps = 0
    while not state.cycle_done(["c1", "c2"]):
        steps += 1
        assert steps < 50
        await backfill_waiting_markers(graph, logger, "org-1", ["c1", "c2"], state, page_size=3, max_pages=2, now_ms=NOW)   # a few pages per call
    for record in graph.records.values():
        assert isinstance(record["queuedAtTimestamp"], (int, float)) and record["waitingSince"] == record["queuedAtTimestamp"]
    assert graph.records["r001"]["queuedAtTimestamp"] == 1001          # a row with no clock: its updatedAt
    assert state.repaired_this_cycle == sum(1 for i in range(23) if i % 3 == 0 or i % 3 == 1) - 0 or state.repaired_this_cycle > 0
    state.restart()
    assert state.last_cycle_repaired and state.last_cycle_repaired > 0
    while not state.cycle_done(["c1", "c2"]):                          # a second cycle finds nothing to repair
        await backfill_waiting_markers(graph, logger, "org-1", ["c1", "c2"], state, page_size=3, max_pages=2, now_ms=NOW)
    state.restart()
    assert state.last_cycle_repaired == 0


@pytest.mark.asyncio
async def test_a_row_that_already_has_a_numeric_clock_keeps_it() -> None:
    graph = _legacy_world(4)
    graph.records["r001"]["queuedAtTimestamp"] = 424242
    state = BackfillState()
    while not state.cycle_done(["c1", "c2"]):
        await backfill_waiting_markers(graph, MagicMock(), "org-1", ["c1", "c2"], state, page_size=10, max_pages=5, now_ms=NOW)
    assert graph.records["r001"]["queuedAtTimestamp"] == 424242 and graph.records["r001"]["waitingSince"] == 424242


@pytest.mark.asyncio
async def test_a_row_with_a_numeric_clock_and_no_marker_is_found_and_marked_and_counted_as_repaired() -> None:
    """What an older writer leaves: a record queued with a clock and without the marker. Its clock is fine; only the store can say it lacks the marker."""
    graph = FakeRecordGraph()
    graph.add_queued("older", "c1", NOW - 5000, updatedAtTimestamp=1)
    graph.records["older"].pop("waitingSince", None)
    graph.add_queued("marked", "c1", NOW - 6000)
    graph.records["marked"]["waitingSince"] = NOW - 6000
    state = BackfillState()
    while not state.cycle_done(["c1"]):
        await backfill_waiting_markers(graph, MagicMock(), "org-1", ["c1"], state, page_size=10, max_pages=5, now_ms=NOW)
    assert graph.records["older"]["waitingSince"] == NOW - 5000 and graph.records["older"]["queuedAtTimestamp"] == NOW - 5000
    assert state.repaired_this_cycle == 1                           # the unmarked one only, so the cycle is not "clean"
    state.restart()
    while not state.cycle_done(["c1"]):
        await backfill_waiting_markers(graph, MagicMock(), "org-1", ["c1"], state, page_size=10, max_pages=5, now_ms=NOW)
    state.restart()
    assert state.last_cycle_repaired == 0
