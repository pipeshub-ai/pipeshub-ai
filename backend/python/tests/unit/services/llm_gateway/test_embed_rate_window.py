"""The in-flight window of one provider key, and ``CrossLoopSemaphore.set_limit``."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from app.services.llm_gateway.embed_window import EmbedWindow
from app.services.llm_gateway.limiter import CrossLoopSemaphore
from tests.support.eventually import until
from tests.support.fresh_module import fresh_copy
from tests.support.log_capture import assert_not_logged
from tests.support.settle import settle


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _window(clock: _Clock, capacity: int = 0, max_inflight: int = 64) -> EmbedWindow:
    return EmbedWindow(clock=clock, capacity=(lambda: capacity), max_inflight=max_inflight)


async def test_set_limit_grow_wakes_waiters_and_shrink_absorbs_releases() -> None:
    sem = CrossLoopSemaphore(1)
    await sem.acquire()
    woke: list[int] = []

    async def waiter(i: int) -> None:
        await sem.acquire()
        woke.append(i)

    tasks = [asyncio.create_task(waiter(i)) for i in range(2)]
    assert await until(lambda: sem.waiting == 2)  # both are in the queue before the limit changes
    assert woke == []
    sem.set_limit(3)  # two more permits: both waiters get one at once
    await settle(asyncio.gather(*tasks))
    assert sorted(woke) == [0, 1] and sem.in_use == 3
    sem.set_limit(1)  # three in use, one allowed: returns are absorbed until in_use fits
    for _ in range(2):
        sem.release()
    assert sem.in_use == 1
    extra = asyncio.create_task(sem.acquire())
    assert await until(lambda: sem.waiting == 1)  # it joined the queue
    assert not extra.done()  # the one permit is still in use
    sem.release()
    await settle(extra)


async def test_set_limit_never_loses_a_permit_on_cancellation() -> None:
    sem = CrossLoopSemaphore(1)
    await sem.acquire()
    waiting = asyncio.create_task(sem.acquire())
    assert await until(lambda: sem.waiting == 1)
    sem.set_limit(2)
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    sem.release()
    assert sem.in_use <= 1
    await settle(sem.acquire())


async def test_window_follows_the_formula_when_not_binding() -> None:
    clock = _Clock()
    w = _window(clock)
    # 2 admissions a second, a slot held 4 s after admission: ceil(1.5 * 2 * 4) = 12 once the average has settled
    gate_cm = w.record()
    gate = gate_cm.__enter__()
    for _ in range(120):
        w.note_admitted(5.0)  # long waits: the process is not the bottleneck, so no growth
        w.note_admitted(5.0)
        async with w.slot(gate) as slot:
            slot.admitted()
            clock.now += 0.0
        w._hold = 4.0
        clock.now += 1.0
        w.tick()
    assert 10 <= w.window <= 12
    gate_cm.__exit__(None, None, None)


async def test_idle_process_decays_to_one_and_has_no_floor_of_five() -> None:
    clock = _Clock()
    w = _window(clock)
    w._w = 20
    for _ in range(200):
        clock.now += 1.0
        w.tick()
    assert w.window == 1
    with w.record() as gate:
        pass
        assert gate.limit == 1


async def _load(w: EmbedWindow, clock: _Clock, gate: object, wait_s: float) -> None:
    """One second in which every slot of the window is in use and a batch is admitted after ``wait_s``."""
    stack = contextlib.AsyncExitStack()
    for _ in range(w.window):
        slot = await stack.enter_async_context(w.slot(gate))  # type: ignore[arg-type]
        slot.admitted()
    w.note_admitted(wait_s)
    clock.now += 1.0
    await stack.aclose()
    w.tick()


async def test_grows_only_when_binding() -> None:
    clock = _Clock()
    w = _window(clock)
    with w.record() as gate:
        seen = [w.window]
        for _ in range(6):  # every slot in use, admitted at once: the process is the bottleneck
            await _load(w, clock, gate, 0.1)
            seen.append(w.window)
        assert seen[-1] > seen[0] and seen == sorted(seen)
        grown = w.window
        for _ in range(6):  # every slot in use, but 30 s in the bucket's queue: not the process
            await _load(w, clock, gate, 30.0)
        assert w.window <= grown


async def test_same_window_with_one_or_many_idle_peers() -> None:
    """There is no share of the fleet in the formula: another key's or process's idle records do not change it."""
    a, b = _Clock(), _Clock()
    wa, wb = _window(a), _window(b)
    for w, c in ((wa, a), (wb, b)):
        with w.record() as gate:
            for _ in range(4):
                async with w.slot(gate) as s:
                    s.admitted()
                    w.note_admitted(0.0)
                    c.now += 1.0
                w.tick()
    assert wa.window == wb.window


def test_cap_eff_follows_reserved_bytes_and_is_never_zero() -> None:
    clock = _Clock()
    capacity = 64 * 1024 * 1024
    w = _window(clock, capacity=capacity)
    reserved = 1_860_000
    for _ in range(50):
        w.note_reserved(reserved)
    expected = max(1, min(64, int(0.75 * capacity / w._reserved)))
    assert w.cap_eff == expected == 26 or abs(w.cap_eff - 26) <= 1
    assert w.bound_by == "rate"  # the window is 1, far below the cap
    w._w = w.cap_eff
    assert w.bound_by == "bytes"
    huge = _window(clock, capacity=capacity)
    huge.note_reserved(10 * capacity)
    assert huge.cap_eff == 1  # a batch bigger than the share: one slot, never 0


def test_cap_eff_at_a_large_budget_is_the_window_cap_not_bytes() -> None:
    w = _window(_Clock(), capacity=256 * 1024 * 1024)
    w.note_reserved(1_860_000)
    w._w = w.cap_eff
    assert w.cap_eff == 64 and w.bound_by == "window"


async def test_a_record_may_use_every_slot_so_a_tail_does_not_strand_the_others() -> None:
    clock = _Clock()
    w = _window(clock)
    w._w = 8
    with w.record() as g1, w.record() as g2:
        assert g1.limit == g2.limit == 8  # the process-wide window bounds the total, not a share per record
    assert w.active_records() == 0


@pytest.mark.parametrize("n", [0, -1])
def test_set_limit_rejects_less_than_one(n: int) -> None:
    with pytest.raises(ValueError):
        CrossLoopSemaphore(1).set_limit(n)


async def test_a_process_that_is_the_bottleneck_goes_straight_to_the_size_the_limit_needs() -> None:
    """1M tokens a minute, batches of 1,040 tokens held for 4.2 s: 0.85 x 1M / 60 / 1,040 x 4.2 = 57 slots in flight."""
    from app.services.llm_gateway.rate_bucket import Cost, RateLimits

    clock = _Clock()
    w = EmbedWindow(clock=clock, capacity=lambda: 0, max_inflight=100, limits=lambda: RateLimits(tpm=1_000_000))
    reached = []
    with w.record() as gate:
        for _ in range(6):
            stack = contextlib.AsyncExitStack()
            for _ in range(w.window):
                slot = await stack.enter_async_context(w.slot(gate))
                slot.admitted()
            w.note_admitted(0.1, Cost(1, 1_040))
            for _ in range(max(0, w.window - 1)):
                w.note_admitted(0.1, Cost(1, 1_040))
            clock.now += 4.2
            await stack.aclose()
            w.tick()
            reached.append(w.window)
    assert reached[-1] >= 57, reached
    assert reached[-1] <= 100


async def test_a_window_that_only_waits_for_the_bucket_is_not_cut_back_by_the_lagging_average() -> None:
    from app.services.llm_gateway.rate_bucket import Cost, RateLimits

    clock = _Clock()
    w = EmbedWindow(clock=clock, capacity=lambda: 0, max_inflight=100, limits=lambda: RateLimits(tpm=1_000_000))
    w._w = 60
    w._hold = 4.2
    with w.record() as gate:
        for _ in range(5):
            stack = contextlib.AsyncExitStack()
            for _ in range(w.window):
                slot = await stack.enter_async_context(w.slot(gate))
                slot.admitted()
            for _ in range(59):  # 14 batches a second go through (4.2 s held), the 30 s average is still near 0; waits are long
                w.note_admitted(8.0, Cost(1, 1_040))
            clock.now += 4.2
            await stack.aclose()
            w.tick()
    assert w.window >= 50  # the 30 s average alone would have said 1.5 x ~2 x 4.2 = 13


def test_the_default_cap_is_128_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider that answers in 4 s and is sent ~700-token batches needs ~75 in flight to use 1M tokens a minute."""
    from app.services.llm_gateway import embed_window

    monkeypatch.delenv("EMBEDDING_INFLIGHT_PER_PROCESS", raising=False)
    assert fresh_copy(embed_window).MAX_INFLIGHT == 128
    monkeypatch.setenv("EMBEDDING_INFLIGHT_PER_PROCESS", "16")
    assert fresh_copy(embed_window).MAX_INFLIGHT == 16
    monkeypatch.setenv("EMBEDDING_INFLIGHT_PER_PROCESS", "abc")  # a typo keeps the default instead of failing the import
    assert fresh_copy(embed_window).MAX_INFLIGHT == 128
    monkeypatch.setenv("EMBEDDING_INFLIGHT_PER_PROCESS", "0")
    assert fresh_copy(embed_window).MAX_INFLIGHT == 1


async def test_a_loaded_window_follows_the_last_seconds_rate_not_only_the_30_second_average() -> None:
    """No limit to size from here: the window can only follow the rate. Mutation: the ``max(average, last second)`` reads the average."""
    from app.services.llm_gateway.rate_bucket import Cost

    clock = _Clock()
    w = EmbedWindow(clock=clock, capacity=lambda: 0, max_inflight=400)
    w._w = 5
    w._hold = 4.0
    with w.record() as gate:
        stack = contextlib.AsyncExitStack()
        for _ in range(5):
            slot = await stack.enter_async_context(w.slot(gate))
            slot.admitted()
        for _ in range(40):  # 40 admissions in the second, long waits at the bucket: not growing, but loaded
            w.note_admitted(8.0, Cost(1, 700))
        clock.now += 1.0
        await stack.aclose()
        w.tick()
    assert w.window >= 1.5 * 40 * 3.0  # 1.5 x the last second's rate x about the hold, not 1.5 x the average (~1.3/s)


async def test_a_busy_window_keeps_its_size_until_the_process_has_been_idle_for_a_while() -> None:
    from app.services.llm_gateway.rate_bucket import RateLimits

    clock = _Clock()
    w = EmbedWindow(clock=clock, capacity=lambda: 0, max_inflight=200, limits=lambda: RateLimits(tpm=1_000_000))
    w._w = 60
    w._hold = 4.0
    w._batch_requests, w._batch_tokens = 1.0, 700.0
    with w.record() as gate:
        stack = contextlib.AsyncExitStack()
        slot = await stack.enter_async_context(w.slot(gate))  # one batch in flight, nothing admitted: busy, not binding
        slot.admitted()
        for _ in range(4):
            clock.now += 1.0
            w.tick()
        assert w.window == 60  # four quiet seconds with work in flight: kept
        await stack.aclose()
        for _ in range(8):
            clock.now += 1.0
            w.tick()
    assert w.window < 60  # idle long enough: back to the formula


async def test_a_process_that_leaves_its_slots_idle_below_the_limit_says_it_is_bound_by_records(caplog: pytest.LogCaptureFixture) -> None:
    """Few batches at a time: slots idle, no queue at the bucket, 20% of the limit used. The window is not what limits it."""
    import logging

    from app.services.llm_gateway.rate_bucket import Cost, RateLimits

    clock = _Clock()
    w = EmbedWindow(clock=clock, capacity=lambda: 0, max_inflight=200, limits=lambda: RateLimits(tpm=1_000_000))
    w._w = 40
    w._hold = 4.0
    with caplog.at_level(logging.WARNING, logger="app.services.llm_gateway.embed_window"), w.record() as gate:
        for _ in range(40):
            stack = contextlib.AsyncExitStack()
            for _ in range(min(4, w.window)):
                slot = await stack.enter_async_context(w.slot(gate))
                slot.admitted()
            w.note_admitted(0.01, Cost(1, 3_000))  # 3k tokens a second: about 20% of what 1M a minute allows (16.7k a second)
            clock.now += 1.0
            await stack.aclose()
            w.tick()
        assert w.bound_by == "records"
    lines = [r for r in caplog.records if r.getMessage() == "embed_rate.bound_by_records"]
    assert len(lines) == 1 and 10 <= lines[0].limit_used_pct <= 40 and lines[0].bound_by == "records"  # once per interval of five minutes, not every second
    assert_not_logged(caplog.records, "MAX_CONCURRENT", "raise")  # it states the constraint, no advice, in any field or traceback


async def test_a_process_using_the_limit_is_not_bound_by_records() -> None:
    from app.services.llm_gateway.rate_bucket import Cost, RateLimits

    clock = _Clock()
    w = EmbedWindow(clock=clock, capacity=lambda: 0, max_inflight=200, limits=lambda: RateLimits(tpm=1_000_000))
    w._w = 40
    w._hold = 4.0
    with w.record() as gate:
        for _ in range(40):
            stack = contextlib.AsyncExitStack()
            for _ in range(w.window):
                slot = await stack.enter_async_context(w.slot(gate))
                slot.admitted()
            w.note_admitted(0.01, Cost(1, 14_000))
            clock.now += 1.0
            await stack.aclose()
            w.tick()
    assert w.bound_by != "records" and not w.supply_bound


async def _run_seconds(w: EmbedWindow, clock: _Clock, seconds: int, tokens_per_second: int, wait_s: float = 0.01) -> None:
    from app.services.llm_gateway.rate_bucket import Cost

    with w.record() as gate:
        for _ in range(seconds):
            stack = contextlib.AsyncExitStack()
            for _ in range(min(4, w.window)):
                slot = await stack.enter_async_context(w.slot(gate))
                slot.admitted()
            w.note_admitted(wait_s, Cost(1, tokens_per_second))
            clock.now += 1.0
            await stack.aclose()
            w.tick()


def _limited_window(clock: _Clock) -> EmbedWindow:
    from app.services.llm_gateway.rate_bucket import RateLimits

    w = EmbedWindow(clock=clock, capacity=lambda: 0, max_inflight=200, limits=lambda: RateLimits(tpm=1_000_000))
    w._w = 40
    w._hold = 4.0
    return w


async def test_a_key_at_its_limit_across_the_fleet_is_not_bound_by_records() -> None:
    """Four processes each use 21% of the limit: the key is at 85%. Judged on its own slice, each looked supply-bound."""
    clock = _Clock()
    w = _limited_window(clock)
    w.note_live(4)  # the bucket says four processes admit
    await _run_seconds(w, clock, 40, 3_500)  # 3.5k tokens a second: 21% of what 1M a minute allows (16.7k a second)
    assert w.used_share() is not None and 0.7 <= w.used_share() <= 1.05
    assert not w.supply_bound and w.bound_by != "records"


async def test_the_same_process_alone_on_the_key_is_bound_by_records() -> None:
    clock = _Clock()
    w = _limited_window(clock)
    w.note_live(1)
    await _run_seconds(w, clock, 40, 3_500)
    assert w.used_share() is not None and w.used_share() < 0.5
    assert w.supply_bound and w.bound_by == "records"


async def test_a_wait_at_the_bucket_means_the_process_is_not_the_one_holding_it_back() -> None:
    """Mutation: the ``p50 < 1 s`` part of the rule dropped. Slots idle and under 50% used, but batches wait seconds to be admitted."""
    clock = _Clock()
    w = _limited_window(clock)
    w.note_live(1)
    await _run_seconds(w, clock, 40, 3_500, wait_s=5.0)
    assert w.used_share() < 0.5 and not w.supply_bound


async def test_the_exporter_snapshot_names_the_bottleneck_and_the_share(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.llm_gateway import embed_window

    # Temporary registries: what the test adds is gone afterwards, whether or not it passes, and the real ones come back.
    monkeypatch.setattr(embed_window, "_WINDOWS", {})
    monkeypatch.setattr(embed_window, "GAUGES", {})
    assert embed_window.metrics_snapshot() is None  # no limited key, no series
    clock = _Clock()
    w = _limited_window(clock)
    embed_window._WINDOWS["k"] = w
    w.note_live(1)
    await _run_seconds(w, clock, 40, 3_500)
    snap = embed_window.metrics_snapshot()
    assert snap is not None and snap["bound_by"] == "records" and snap["supply_bound_total"] == 1.0 and snap["used_share"] < 0.5


async def test_a_request_limit_alone_counts_toward_the_share_of_the_limit() -> None:
    """``RateLimits(rpm=...)`` with no token limit: the share is the admitted requests over what the limit allows. Mutation: the
    share reads tokens only and is None here, so a process that holds the key far below its limit is never called supply-bound."""
    from app.services.llm_gateway.rate_bucket import Cost, RateLimits

    clock = _Clock()
    w = EmbedWindow(clock=clock, capacity=lambda: 0, max_inflight=200, limits=lambda: RateLimits(rpm=600))
    w._w = 40
    w._hold = 4.0
    w.note_live(1)
    with w.record() as gate:
        for _ in range(40):
            stack = contextlib.AsyncExitStack()
            slot = await stack.enter_async_context(w.slot(gate))
            slot.admitted()
            w.note_admitted(0.01, Cost(1, 0))  # one request a second: about 12% of the 8.5 a second that 600 a minute allows
            clock.now += 1.0
            await stack.aclose()
            w.tick()
    assert w.used_share() is not None and 0.05 <= w.used_share() <= 0.3
    assert w.supply_bound and w.bound_by == "records"


async def test_slot_use_is_measured_over_time_not_at_the_instant_a_batch_ends() -> None:
    """One slot, batches back to back: it is in use the whole time. Mutation: the share samples the slots when a batch ends (zero
    at that instant, because the next batch has not taken the slot yet), so it reads an idle window."""
    clock = _Clock()
    w = _window(clock, max_inflight=1)
    with w.record() as gate:
        for _ in range(25):
            async with w.slot(gate) as slot:
                slot.admitted()
                clock.now += 1.0
    assert w._util >= 0.9, w._util


async def test_the_snapshot_advances_the_window_after_its_work_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing ticks a window once embedding stops; the exporter's read does. Mutation: the snapshot reads the last verdict, which
    stays supply-bound for hours."""
    from app.services.llm_gateway import embed_window

    monkeypatch.setattr(embed_window, "_WINDOWS", {})
    monkeypatch.setattr(embed_window, "GAUGES", {})
    clock = _Clock()
    w = _limited_window(clock)
    embed_window._WINDOWS["k"] = w
    w.note_live(1)
    await _run_seconds(w, clock, 40, 3_500)
    assert embed_window.metrics_snapshot()["bound_by"] == "records"
    clock.now += 3600.0  # an hour without a batch
    snap = embed_window.metrics_snapshot()
    assert snap["bound_by"] != "records" and not w.supply_bound and snap["used_share"] < 0.05


async def test_an_idle_hour_after_the_last_batch_is_not_counted_as_busy_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The last batch finishes less than a second before the window is recomputed, so its admission is still pending. An hour
    later the recompute must count only the time work was seen, not the hour. Mutation: the whole interval counts as busy, and a
    tiny positive rate with low utilisation raises a new records warning for work that is long gone."""
    from app.services.llm_gateway import embed_window
    from app.services.llm_gateway.rate_bucket import Cost

    monkeypatch.setattr(embed_window, "_WINDOWS", {})
    monkeypatch.setattr(embed_window, "GAUGES", {})
    clock = _Clock()
    w = _limited_window(clock)
    w.note_live(1)
    # Work too short to reach the supply-bound verdict: its busy streak is below the warm-up.
    with w.record() as gate:
        async with w.slot(gate) as slot:
            slot.admitted()
            w.note_admitted(0.01, Cost(1, 10))
            clock.now += 0.2  # the batch ends inside the first interval: the admission stays pending
    assert w._busy_s == 0.0
    before = w.supply_bound_total
    clock.now += 3600.0  # an hour with nothing to do
    w.tick()
    assert w._busy_s < 5.0, w._busy_s  # the hour is not busy time
    assert not w.supply_bound and w.supply_bound_total == before


async def test_a_quiet_stretch_before_the_first_batch_is_not_counted_as_busy_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Thirty seconds pass with no tick, then one batch is admitted outside a window slot (a record without a gate, an image chunk).
    Only the time since it was admitted is busy. Mutation: the whole interval before it counts, which reaches the warm-up with no
    sustained work behind it."""
    from app.services.llm_gateway import embed_window
    from app.services.llm_gateway.rate_bucket import Cost

    monkeypatch.setattr(embed_window, "_WINDOWS", {})
    monkeypatch.setattr(embed_window, "GAUGES", {})
    clock = _Clock()
    w = _limited_window(clock)
    w.note_live(1)
    clock.now += 30.0  # nothing to do, and nothing ticks the window
    w.note_admitted(0.01, Cost(1, 10))
    clock.now += 0.5
    w.tick()
    assert w._busy_s <= 0.5, w._busy_s


def test_a_lower_byte_cap_applies_to_the_next_slot_grant() -> None:
    """A batch reserves enough to lower the byte cap from eight slots to one: no further slot is granted on the old size until the
    next recompute. Mutation: the reported cap drops while the semaphore keeps the old limit."""
    clock = _Clock()
    w = EmbedWindow(clock=clock, capacity=lambda: 1000, max_inflight=128)
    with w._lock:
        w._w = 8  # the window had grown to eight slots
        w._apply_locked()
    w.note_reserved(1000)  # three quarters of the capacity hold less than one such batch: the cap is one slot
    assert w._w == 1
    assert w._sem.limit == 1


async def test_the_supply_count_survives_a_limit_being_removed_from_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The count is a lifetime total of this process. Mutation: it sums the keys that have a limit now, so removing one key's
    limit lowers a counter."""
    from app.services.llm_gateway import embed_window

    monkeypatch.setattr(embed_window, "_WINDOWS", {})
    monkeypatch.setattr(embed_window, "GAUGES", {})
    clock = _Clock()
    for name in ("a", "b"):  # each window is built when it starts to work, so its first interval is not forty idle seconds
        embed_window._WINDOWS[name] = _limited_window(clock)
        embed_window._WINDOWS[name].note_live(1)
        await _run_seconds(embed_window._WINDOWS[name], clock, 40, 3_500)
    two = embed_window._WINDOWS["b"]
    assert embed_window.metrics_snapshot()["supply_bound_total"] == 2.0
    two._limits = lambda: None  # the operator removed that key's limit
    assert embed_window.metrics_snapshot()["supply_bound_total"] == 2.0
