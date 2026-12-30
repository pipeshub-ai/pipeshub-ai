"""The refresh loop of pipeshub_records_by_indexing_status: one reporting worker counts, the next count waits for 1% duty, the store
is given the count's timeout, a failed count is logged once without its text, and a failed count drops the series when the next
count would start after the last success is three of its intervals old, so a count that old is never served."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import pytest

from app import platform_events
from app.core.org_context import current_or_system
from app.modules.indexing import record_status_metrics as rsm
from app.plugins.telemetry import ops_exporter as ox
from app.utils import error_class
from app.utils.logger import log_record_fields
from tests.support.log_capture import failure_line

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

LOG = logging.getLogger("record-status-metrics-test")
SECRET = "SENTINEL-driver-text"
SERIES = "pipeshub_records_by_indexing_status"


@pytest.fixture(autouse=True)
def _no_series() -> Iterator[None]:
    ox.set_record_status_counts(None)
    yield
    ox.set_record_status_counts(None)


class _Graph:
    """Answers each count with the next of ``answers``: a dict, an exception to raise, a function called mid-count that returns the
    dict, or ``(answer, seconds it takes)``; a bare answer takes ``took`` seconds. ``now`` is the loop's clock, which the fake sleep
    moves too."""

    def __init__(self, *answers: object, took: float = 0.5) -> None:
        self.answers = list(answers)
        self.took, self.now = took, 0.0
        self.calls = 0
        self.contexts: list[str] = []
        self.timeouts: list[float | None] = []

    def clock(self) -> float:
        return self.now

    async def count_records_by_indexing_status(self, *, timeout: float | None = None) -> dict[str, int]:
        self.calls += 1
        self.timeouts.append(timeout)
        self.contexts.append(current_or_system().kind)
        answer, took = (a if isinstance(a := self.answers.pop(0), tuple) else (a, self.took))
        self.now += took
        if isinstance(answer, BaseException):
            raise answer
        return answer() if callable(answer) else answer


async def _run(graph: _Graph, rounds: int, *, should_run=lambda: True, seen=None) -> list[float]:
    """Run the loop for ``rounds`` refreshes; ``seen`` gets the served COMPLETED count after each (None: no series). Returns the waits."""
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        graph.now += seconds
        if seen is not None:
            seen.append(_served().get("COMPLETED"))
        if len(waits) == rounds:
            raise asyncio.CancelledError

    def counted(_name: str, payload: Mapping[str, Any]) -> None:
        # The exporter's listener, on the loop's own clock.
        if payload["records_by_status"] is None:
            ox.set_record_status_counts(None)
        else:
            ox.set_record_status_counts(payload["records_by_status"], fresh_until=payload["fresh_until"], clock=graph.clock)

    unsubscribe = platform_events.on(rsm.COUNTED, counted)
    try:
        with pytest.raises(asyncio.CancelledError):
            await rsm.refresh_record_status(graph, LOG, should_run, clock=graph.clock, sleep=sleep)  # type: ignore[arg-type]
    finally:
        unsubscribe()
    return waits


def _served() -> dict[str, float]:
    return {labels[0]: value for labels, value in ox.record_status_metrics().get(SERIES, [])}


def _failed_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "indexing.status_counts.failed"]


async def test_a_count_is_served_for_every_status_with_strays_and_missing_ones_as_unknown(caplog: pytest.LogCaptureFixture) -> None:
    graph = _Graph({"COMPLETED": 5, "FAILED": 2, "unknown": 1, "NOT_A_STATUS": 3})
    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        await _run(graph, 1)

    served = _served()
    assert set(served) == ox.RECORD_STATUSES                        # every status of the closed set, zeros too
    assert (served["COMPLETED"], served["FAILED"], served["unknown"], served["QUEUED"]) == (5.0, 2.0, 4.0, 0.0)
    assert sum(served.values()) == 11                                # sums to every record the store counted
    assert graph.contexts == ["system"]                              # PostgreSQL counts every org only under a system context
    assert graph.timeouts == [rsm.TIMEOUT_S]                         # the store stops the count itself, not only the loop's wait
    [line] = [r for r in caplog.records if r.getMessage() == "indexing.status_counts"]
    fields = log_record_fields(line)
    assert (line.levelno, fields["completed"], fields["unknown"], fields["queued"]) == (logging.INFO, 5, 4, 0)


async def test_the_next_count_waits_a_minute_or_a_hundred_times_the_last_one() -> None:
    assert await _run(_Graph({}, {}, took=0.2), 2) == [60.0, 60.0]
    assert await _run(_Graph({}, RuntimeError("down"), took=3.0), 2) == [300.0, 300.0]   # a failed one counts too


async def test_a_worker_that_does_not_report_never_counts() -> None:
    graph = _Graph()
    assert await _run(graph, 3, should_run=lambda: False) == [60.0, 60.0, 60.0]
    assert graph.calls == 0 and ox.record_status_metrics() == {}


async def test_fast_failures_drop_the_series_before_the_last_success_is_three_intervals_old(caplog: pytest.LogCaptureFixture) -> None:
    down = [ConnectionError(SECRET) for _ in range(3)]
    seen: list[float | None] = []
    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        await _run(_Graph({"COMPLETED": 7}, *down, {"COMPLETED": 8}), 5, seen=seen)

    # success at 0.5 s (interval 60 s, fresh until 180.5 s): the first miss ends at 61 s and the next count starts at 121 s (kept); the
    # second ends at 121.5 s and the next would start at 181.5 s, past it (dropped). The next success serves again.
    assert seen == [7.0, 7.0, None, None, 8.0]
    failed = _failed_lines(caplog)
    assert [log_record_fields(r)["series_dropped"] for r in failed] == [False, True, False]
    failure_line(failed[:1], "indexing.status_counts.failed", error_class.classify_error(down[0]), logging.WARNING, SECRET)
    assert all(r.levelno == logging.WARNING and SECRET not in r.getMessage() for r in failed)


async def test_a_slow_failure_backs_off_and_drops_the_old_count_by_its_age_not_by_the_number_of_misses() -> None:
    seen: list[float | None] = []
    # success at 0.5 s (fresh until 180.5 s); a 60 s failure ends at 120.5 s and backs off 6000 s, so the next count would start
    # long past freshness: the count is dropped at that failure, not served through the back-off.
    waits = await _run(_Graph({"COMPLETED": 7}, (TimeoutError(), 60.0), RuntimeError("down")), 3, seen=seen)
    assert waits == [60.0, 6000.0, 60.0]
    assert seen == [7.0, None, None]


async def test_the_interval_in_force_at_the_success_sets_how_long_its_count_is_kept() -> None:
    seen: list[float | None] = []
    # a 2 s success: interval 200 s, fresh until 602 s; fast misses end at 202.5, 263, ... 505 s (next count by 565 s: kept) and
    # 565.5 s (next would start at 625.5 s: dropped).
    await _run(_Graph(({"COMPLETED": 7}, 2.0), *[RuntimeError("down") for _ in range(8)]), 9, seen=seen)
    assert seen == [7.0] * 7 + [None, None]


async def test_a_count_still_running_past_the_deadline_of_the_last_success_does_not_keep_it_served() -> None:
    during: list[float | None] = []

    def slow_count() -> dict[str, int]:
        graph.now = 310.0                                  # the count started at 282.5 and runs past 301
        during.append(_served().get("COMPLETED"))
        graph.now = 342.5
        return {"COMPLETED": 9}

    # a 1 s success: interval 100 s, fresh until 301 s; fast misses end at 101.5, 162 and 222.5 s, each with its next count by
    # 282.5 s (kept); the count from 282.5 s runs 60 s.
    seen: list[float | None] = []
    graph = _Graph(({"COMPLETED": 7}, 1.0), *[RuntimeError("down") for _ in range(3)], (slow_count, 0.0))
    await _run(graph, 5, seen=seen)
    assert during == [None]                                # absent from 301 s although no count has failed since
    assert seen == [7.0, 7.0, 7.0, 7.0, 9.0]               # the next success serves again


async def test_a_count_that_does_not_answer_is_abandoned_as_a_miss(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(rsm, "TIMEOUT_S", 0.01)
    never = asyncio.Event()

    class _Hung(_Graph):
        async def count_records_by_indexing_status(self, *, timeout: float | None = None) -> dict[str, int]:
            await never.wait()
            return {}

    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        await _run(_Hung(), 1)
    [line] = _failed_lines(caplog)
    assert log_record_fields(line)["error_type"] == "TimeoutError"
