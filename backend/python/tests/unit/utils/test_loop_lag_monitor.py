"""Event-loop lag monitor (app.utils.loop_lag_monitor)."""

import asyncio
import logging
import threading
import time

import pytest

from app.utils import loop_lag_monitor
from app.utils.loop_lag_monitor import (
    LoopLagMonitor,
    loop_held_seconds,
    loop_lag_monitor_from_env,
)
from tests.support.eventually import until
from tests.support.loop_clock import holdable_loop_time


class _Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def logger() -> logging.Logger:
    log = logging.getLogger("test_loop_lag_monitor")
    log.setLevel(logging.DEBUG)
    return log


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


def test_lag_under_the_threshold_is_recorded_but_not_logged(logger, caplog) -> None:
    monitor = LoopLagMonitor(logger, "worker", warn_after=1.0, stack_after=None, clock=_Clock())
    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor.observe(0.2)
        monitor.observe(0.4)

    assert _warnings(caplog) == []
    stats = monitor.stats()
    assert stats["samples"] == 2
    assert stats["last_lag_s"] == 0.4
    assert stats["max_lag_s"] == 0.4
    assert stats["late_wakeups"] == 0


def test_late_wakeups_are_reported_at_most_once_per_period(logger, caplog) -> None:
    clock = _Clock()
    monitor = LoopLagMonitor(
        logger, "worker", warn_after=1.0, warn_every=10.0, stack_after=None, clock=clock,
    )
    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor.observe(1.5)
        clock.now += 2
        monitor.observe(4.0)
        clock.now += 2
        monitor.observe(2.0)
        clock.now += 10
        monitor.observe(1.2)

    warnings = _warnings(caplog)
    assert len(warnings) == 2
    assert "lagged 1.50s" in warnings[0]
    # The second line carries what the suppressed ones saw.
    assert "lagged 1.20s (worst 4.00s over 3 late wake-up(s)" in warnings[1]
    assert monitor.stats()["late_wakeups"] == 4
    assert monitor.stats()["max_lag_s"] == 4.0


def test_recent_maximum_resets_after_its_window(logger) -> None:
    clock = _Clock()
    monitor = LoopLagMonitor(logger, "worker", warn_after=100, stack_after=None, clock=clock)
    monitor.observe(3.0)
    clock.now += 61
    monitor.observe(0.1)

    assert monitor.stats()["max_lag_recent_s"] == 0.1
    assert monitor.stats()["max_lag_s"] == 3.0


def test_a_stalled_loop_logs_what_its_thread_is_executing_once(logger, caplog) -> None:
    clock = _Clock()
    monitor = LoopLagMonitor(logger, "worker", interval=0.5, stack_after=2.0, clock=clock)
    blocked = threading.Event()
    release = threading.Event()

    def stuck_in_a_blocking_call() -> None:
        blocked.set()
        release.wait(5)

    thread = threading.Thread(target=stuck_in_a_blocking_call)
    thread.start()
    try:
        assert blocked.wait(5)
        monitor._loop_thread_id = thread.ident
        monitor._last_tick = (clock.now, 0.0)
        with caplog.at_level(logging.WARNING, logger=logger.name):
            clock.now += 1.0
            assert monitor.check_stalled() is False
            clock.now += 2.0
            assert monitor.check_stalled() is True
            clock.now += 5.0
            assert monitor.check_stalled() is False
    finally:
        release.set()
        thread.join()

    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "has not run for 2.5s" in warnings[0]
    assert "stuck_in_a_blocking_call" in warnings[0]
    assert monitor.stats()["stalls_with_stack"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("cpu_used", "shown"), [(3.0, "3.0s"), (0.04, "0.0s")])
async def test_a_stall_reports_the_process_cpu_time_since_the_last_tick(logger, caplog, cpu_used: float, shown: str) -> None:
    clock = _Clock()
    cpu = _Clock(10.0)
    monitor = LoopLagMonitor(logger, "worker", interval=0.02, stack_after=None, clock=clock, cpu_clock=cpu)
    monitor.start()
    try:
        # CPU time used before the last tick is not part of the stall.
        cpu.now = 50.0
        seen = monitor.samples
        assert await until(lambda: monitor.samples > seen)
        # Set only now, so no watchdog thread runs beside this test's own check.
        monitor.stack_after = 2.0
        clock.now += 3.0
        cpu.now += cpu_used
        with caplog.at_level(logging.WARNING, logger=logger.name):
            assert monitor.check_stalled() is True
    finally:
        monitor.stop()

    (line,) = _warnings(caplog)
    assert f"(process CPU time: {shown} in the 3.0s since its last tick); it is executing:\n" in line


@pytest.mark.asyncio
async def test_a_check_during_a_tick_reads_both_times_from_the_same_tick(logger, caplog) -> None:
    clock = _Clock()
    cpu = _Clock(10.0)
    check_on_next_read = False

    def read_cpu() -> float:
        nonlocal check_on_next_read
        if check_on_next_read:
            # The loop thread is held here, in the middle of its tick, while the watchdog checks.
            check_on_next_read = False
            clock.now += 3.0
            monitor.check_stalled()
        return cpu.now

    monitor = LoopLagMonitor(logger, "worker", interval=0.02, stack_after=None, clock=clock, cpu_clock=read_cpu)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor.start()
        try:
            # Set only now, so no watchdog thread runs beside this test's own check.
            monitor.stack_after = 2.0
            clock.now += 1.0
            cpu.now += 5.0
            check_on_next_read = True
            assert await until(lambda: monitor.samples > 0)
        finally:
            monitor.stop()

    (line,) = _warnings(caplog)
    # Both since start(): not the interrupted tick's 3.0s beside the CPU time of the longer span.
    assert "(process CPU time: 5.0s in the 4.0s since its last tick)" in line


@pytest.mark.asyncio
async def test_monitor_measures_a_blocked_loop(logger, caplog) -> None:
    monitor = LoopLagMonitor(logger, "worker", interval=0.02, warn_after=0.1, stack_after=None)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor.start()
        try:
            await asyncio.sleep(0.05)
            time.sleep(0.25)  # holds the loop, as a blocking parse would
            await asyncio.sleep(0.05)
        finally:
            monitor.stop()
            await asyncio.sleep(0)

    assert monitor.stats()["max_lag_s"] >= 0.15
    assert any("Event loop worker lagged" in w for w in _warnings(caplog))


@pytest.mark.asyncio
async def test_watchdog_thread_reports_a_blocked_loop(logger, caplog) -> None:
    monitor = LoopLagMonitor(logger, "worker", interval=0.02, warn_after=10, stack_after=0.1)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor.start()
        try:
            await asyncio.sleep(0.05)
            time.sleep(0.4)
            await asyncio.sleep(0.05)
        finally:
            monitor.stop()
            await asyncio.sleep(0)

    stall_lines = [w for w in _warnings(caplog) if "has not run for" in w]
    assert len(stall_lines) == 1
    assert "test_watchdog_thread_reports_a_blocked_loop" in stall_lines[0]


async def _yield_to_the_monitor() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_hold_still_in_progress_counts_before_the_monitor_wakes(logger, monkeypatch) -> None:
    hold = holdable_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    monitor = LoopLagMonitor(logger, "worker", warn_after=100, stack_after=None, clock=loop.time)
    monitor.start()
    try:
        await _yield_to_the_monitor()
        start = loop.time()
        hold(9.0)
        # Its tick was due 0.5 s after the start; the hold is read from there.
        assert loop_held_seconds(start) == pytest.approx(8.5)
        assert monitor.samples == 0
    finally:
        monitor.stop()


@pytest.mark.asyncio
async def test_only_the_hold_that_just_ended_is_read(logger, monkeypatch) -> None:
    hold = holdable_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    monitor = LoopLagMonitor(logger, "worker", warn_after=100, stack_after=None, clock=loop.time)
    monitor.start()
    try:
        await _yield_to_the_monitor()
        start = loop.time()
        hold(9.0)
        assert loop_held_seconds(start) == pytest.approx(8.5)
        await _yield_to_the_monitor()
        # Recorded by the monitor's late tick: the same hold, not counted again.
        assert monitor.samples == 1
        assert loop_held_seconds(start) == pytest.approx(8.5)
        # Followed by on-time ticks, it overlapped whatever was still waiting and delayed nothing.
        await asyncio.sleep(0.6)
        assert loop_held_seconds(start) == 0.0
        # A later, shorter hold is read alone: neither the longest since the start nor the sum.
        hold(3.0)
        await _yield_to_the_monitor()
        assert loop_held_seconds(start) == pytest.approx(2.6)
        # A hold that ended before the call started says nothing about it.
        assert loop_held_seconds(loop.time()) == 0.0
    finally:
        monitor.stop()


@pytest.mark.asyncio
async def test_a_restarted_monitor_stays_registered(logger, monkeypatch) -> None:
    hold = holdable_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    monitor = LoopLagMonitor(logger, "worker", warn_after=100, stack_after=None, clock=loop.time)
    monitor.start()
    await _yield_to_the_monitor()
    monitor.stop()
    monitor.start()
    try:
        # The first task's cancellation lands now, after the restart.
        await _yield_to_the_monitor()
        start = loop.time()
        hold(9.0)
        assert loop_held_seconds(start) == pytest.approx(8.5)
    finally:
        monitor.stop()


@pytest.mark.asyncio
async def test_only_the_watched_loop_reads_the_monitor(logger) -> None:
    clock = _Clock()
    assert loop_held_seconds(clock.now) == 0.0
    monitor = LoopLagMonitor(logger, "worker", warn_after=100, stack_after=None, clock=clock)
    monitor.start()
    try:
        await _yield_to_the_monitor()
        start = clock.now
        clock.now += 9.0
        assert loop_held_seconds(start) == pytest.approx(8.5)

        async def read_on_another_loop() -> float:
            return loop_held_seconds(start)

        assert await asyncio.to_thread(asyncio.run, read_on_another_loop()) == 0.0
    finally:
        # From another thread, as the indexing consumers stop it.
        await asyncio.to_thread(monitor.stop)
    assert loop_held_seconds(start) == 0.0


@pytest.mark.asyncio
async def test_a_monitor_left_by_a_closed_loop_is_not_read(logger, monkeypatch) -> None:
    clock = _Clock()
    stale = LoopLagMonitor(logger, "worker", stack_after=None, clock=clock)
    closed = asyncio.new_event_loop()
    closed.close()
    monkeypatch.setattr(stale, "_loop", closed)
    monkeypatch.setattr(stale, "_due", clock.now)
    monkeypatch.setitem(loop_lag_monitor._monitors, threading.get_ident(), stale)
    clock.now += 60.0
    assert stale.held_since(0.0) == 60.0
    assert loop_held_seconds(0.0) == 0.0


def test_interval_must_be_positive(logger) -> None:
    with pytest.raises(ValueError):
        LoopLagMonitor(logger, "worker", interval=0)


def test_env_can_switch_the_monitor_off_or_tune_it(monkeypatch, logger) -> None:
    monkeypatch.setenv("INDEXING_LOOP_LAG_WARN_SECONDS", "0")
    assert loop_lag_monitor_from_env(logger, "worker") is None

    monkeypatch.setenv("INDEXING_LOOP_LAG_WARN_SECONDS", "0.25")
    monkeypatch.setenv("INDEXING_LOOP_STALL_STACK_SECONDS", "0")
    monitor = loop_lag_monitor_from_env(logger, "worker")
    assert monitor is not None
    assert monitor.warn_after == 0.25
    assert monitor.stack_after is None

    monkeypatch.delenv("INDEXING_LOOP_LAG_WARN_SECONDS")
    monkeypatch.delenv("INDEXING_LOOP_STALL_STACK_SECONDS")
    monitor = loop_lag_monitor_from_env(logger, "worker")
    assert monitor is not None
    assert (monitor.warn_after, monitor.stack_after) == (1.0, 5.0)
