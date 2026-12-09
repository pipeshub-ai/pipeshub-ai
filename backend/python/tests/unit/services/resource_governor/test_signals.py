"""The read-only measurements: record lead time, cluster lease wait, vector store writes."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from app.services.messaging import consumer_concurrency as cc
from app.services.resource_governor import signals
from app.services.resource_governor.models import ParseTier
from app.services.resource_governor.signals import (
    LEAD_PRIOR_S,
    LeaseWaitMeter,
    RecordLeadMeter,
    VectorWriteStats,
)
from app.utils import indexing_timing as timing

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _fresh_defaults() -> Iterator[None]:
    signals.set_default_lead_meter(RecordLeadMeter())
    yield
    signals.set_default_lead_meter(None)


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


# -- lead time ----------------------------------------------------------------------------------------------------------


def test_lead_prior_and_landing() -> None:
    meter = RecordLeadMeter()
    reading = meter.snapshot()
    assert reading.prior and reading.seconds == LEAD_PRIOR_S and reading.samples == 0
    for s in (1.0, 2.0, 3.0, 4.0):
        meter.observe(s)
    assert meter.snapshot().prior and meter.snapshot().seconds == LEAD_PRIOR_S  # four landed: still the prior
    meter.observe(5.0)
    reading = meter.snapshot()
    assert not reading.prior and reading.samples == 5 and reading.total == 5
    assert reading.seconds == 5.0  # p90 of five samples is the largest


def test_lead_is_p90_of_the_last_64() -> None:
    meter = RecordLeadMeter()
    for _ in range(100):
        meter.observe(100.0)  # old, slow records
    for i in range(64):
        meter.observe(float(i))  # the window now holds only these
    reading = meter.snapshot()
    assert reading.samples == 64 and reading.total == 164
    assert reading.seconds == 57.0  # ceil(0.9 * 64) = 58th smallest of 0..63


def test_lead_ignores_bad_samples() -> None:
    meter = RecordLeadMeter()
    for bad in (-1.0, float("nan"), float("inf")):
        meter.observe(bad)
    assert meter.snapshot().total == 0


def test_a_record_reports_its_lead_once_at_its_first_embedding() -> None:
    timeline = timing.RecordTimeline("r1", started=0.0)
    token = timing._current.set(timeline)
    try:
        timing.note_embed_started()  # not admitted yet: nothing to measure
        assert signals.get_default_lead_meter().snapshot().total == 0
    finally:
        timing._current.reset(token)
    timeline = timing.RecordTimeline("r2", started=0.0)
    timeline.mark(timing.ADMITTED, at=10.0)
    token = timing._current.set(timeline)
    try:
        timing.note_embed_started()
        timing.note_embed_started()  # the record's later batches do not count
    finally:
        timing._current.reset(token)
    assert signals.get_default_lead_meter().snapshot().total == 1


def test_no_record_context_reports_nothing() -> None:
    timing.note_embed_started()
    assert signals.get_default_lead_meter().snapshot().total == 0


# -- lease wait ---------------------------------------------------------------------------------------------------------


def test_lease_wait_includes_the_age_of_the_oldest_record_still_waiting() -> None:
    clock = Clock()
    meter = LeaseWaitMeter(clock=clock)
    token = meter.entered("indexing")
    clock.now += 12.0  # still waiting: nothing has ended, but the lease is already 12 s late
    reading = meter.snapshot()
    assert reading.oldest_waiting_s == pytest.approx(12.0) and reading.waiting == 1
    assert reading.max_wait_s == 0.0
    assert reading.wait_s == pytest.approx(12.0)
    meter.left(token)
    reading = meter.snapshot()
    assert reading.waiting == 0 and reading.oldest_waiting_s == 0.0
    assert reading.max_wait_s == pytest.approx(12.0) and reading.wait_s == pytest.approx(12.0)
    assert reading.records_total == 1 and reading.wait_total_s == pytest.approx(12.0)


def test_lease_wait_window_forgets_old_waits_but_totals_stay() -> None:
    clock = Clock()
    meter = LeaseWaitMeter(clock=clock)
    token = meter.entered("indexing")
    clock.now += 3.0
    meter.left(token)
    meter.immediate("indexing")
    clock.now += 10.0
    reading = meter.snapshot()
    assert reading.max_wait_s == 0.0 and reading.records_in_window == 0
    assert reading.records_total == 2 and reading.wait_total_s == pytest.approx(3.0)
    assert meter.snapshot() == reading  # reading changes nothing


def test_lease_wait_is_the_index_pools_only_by_default() -> None:
    clock = Clock()
    meter = LeaseWaitMeter(clock=clock)
    meter.entered("parsing")
    clock.now += 30.0
    assert meter.snapshot().wait_s == 0.0 and meter.snapshot().waiting == 0
    assert meter.window(5.0, index_only=False).oldest_waiting_s == pytest.approx(30.0)
    meter.entered("indexing:priority")
    clock.now += 2.0
    assert meter.snapshot().oldest_waiting_s == pytest.approx(2.0)


async def test_the_backlog_feeds_the_meter_from_the_lease_phase() -> None:
    backlog = cc.AdmissionBacklog()
    clock = Clock()
    backlog.lease_meter = LeaseWaitMeter(clock=clock)
    host = type("Host", (), {"admission_backlog": backlog})()
    release = asyncio.Event()

    async def lease() -> bool:
        await release.wait()
        return True

    async def instant() -> bool:
        return True

    assert await cc.in_phase(host, cc.PHASE_LEASE, ParseTier.HEAVY, None, instant(), pool="indexing")
    assert backlog.lease_meter.snapshot().records_total == 1  # a lease granted at once is a record with no wait

    task = asyncio.ensure_future(cc.in_phase(host, cc.PHASE_LEASE, ParseTier.HEAVY, None, lease(), pool="indexing"))
    await asyncio.sleep(0)
    clock.now += 7.0
    reading = backlog.lease_meter.snapshot()
    assert reading.waiting == 1 and reading.oldest_waiting_s == pytest.approx(7.0)  # visible while it waits
    release.set()
    assert await task
    reading = backlog.lease_meter.snapshot()
    assert reading.waiting == 0 and reading.max_wait_s == pytest.approx(7.0) and reading.records_total == 2


async def test_other_phases_and_cancelled_waits_are_handled() -> None:
    backlog = cc.AdmissionBacklog()
    host = type("Host", (), {"admission_backlog": backlog})()

    async def never() -> bool:
        await asyncio.Event().wait()
        return True

    other = asyncio.ensure_future(cc.in_phase(host, cc.PHASE_PARSE, ParseTier.HEAVY, None, never(), pool="parsing"))
    await asyncio.sleep(0)
    assert backlog.lease_meter.window(5.0, index_only=False).waiting == 0  # only the lease phase is measured
    other.cancel()
    leased = asyncio.ensure_future(cc.in_phase(host, cc.PHASE_LEASE, ParseTier.HEAVY, None, never(), pool="indexing"))
    await asyncio.sleep(0)
    assert backlog.lease_meter.snapshot().waiting == 1
    leased.cancel()
    await asyncio.gather(other, leased, return_exceptions=True)
    reading = backlog.lease_meter.snapshot()
    assert reading.waiting == 0 and reading.records_total == 1  # a cancelled wait ends the record's wait too
    assert backlog.totals()[ParseTier.HEAVY][cc.PHASE_LEASE] == 0  # and the backlog counts are as before


# -- vector writes ------------------------------------------------------------------------------------------------------


def test_write_ratio_needs_enough_flushes() -> None:
    stats = VectorWriteStats()
    for _ in range(31):
        stats.note_flush(500, 0.5, ok=True)
    assert stats.snapshot().ratio is None
    stats.note_flush(500, 0.5, ok=True)
    assert stats.snapshot().ratio == pytest.approx(1.0)


def test_write_ratio_moves_when_the_store_slows_down_and_back() -> None:
    stats = VectorWriteStats()
    for _ in range(64):
        stats.note_flush(500, 0.5, ok=True)
    assert stats.snapshot().ratio == pytest.approx(1.0)
    for _ in range(16):
        stats.note_flush(500, 2.0, ok=True)  # four times slower per point
    assert stats.snapshot().ratio == pytest.approx(4.0)
    for _ in range(16):
        stats.note_flush(500, 0.5, ok=True)
    assert stats.snapshot().ratio == pytest.approx(1.0)


def test_write_errors_are_counted_and_do_not_pollute_the_ratio() -> None:
    stats = VectorWriteStats()
    for _ in range(40):
        stats.note_flush(500, 0.5, ok=True)
    stats.note_flush(500, 999.0, ok=False)
    reading = stats.snapshot()
    assert reading.errors_total == 1 and reading.flushes_total == 41 and reading.points_total == 40 * 500
    assert reading.ratio == pytest.approx(1.0)
    assert stats.snapshot() == reading  # reading changes nothing
