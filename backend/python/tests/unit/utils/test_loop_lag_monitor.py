"""Event-loop lag monitor (app.utils.loop_lag_monitor)."""

import asyncio
import gc
import logging
import re
import sys
import threading
import time
from collections import deque
from types import CodeType

import pytest

from app.utils import loop_lag_monitor
from app.utils.loop_lag_monitor import (
    LoopLagMonitor,
    loop_held_seconds,
    loop_lag_monitor_from_env,
    process_late_share,
)
from tests.support.blocked_on_lock import POLL_S, STILL_POLLS
from tests.support.eventually import until
from tests.support.loop_clock import holdable_loop_time
from tests.support.settle import SETTLE_S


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


def test_a_stalled_loop_logs_what_its_thread_is_executing_once(logger, caplog, monkeypatch) -> None:
    # A watch of its own: a real collection in the test process must not show in the line.
    monkeypatch.setattr(loop_lag_monitor, "_collector", loop_lag_monitor._CollectorWatch())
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
        monitor._last_tick = clock.now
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
    assert warnings[0].endswith(
        "\nGarbage collection: none in progress; none of 0.1s or longer ended during this stall"
    )
    # Never started, so no tick has a CPU time: the line says so and still carries the stack.
    assert "\nCPU time in the 3.0s since the loop's last tick: not available\n" in warnings[0]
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
    assert "CPU time in the 3.0s since the loop's last tick: " in line
    assert f"whole process {shown}\n" in line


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
            clock.now += 0.9
            cpu.now += 5.0
            check_on_next_read = True
            assert await until(lambda: monitor.samples > 0)
        finally:
            monitor.stop()

    (line,) = _warnings(caplog)
    # Both since start(): not the interrupted tick's 3.0s beside the CPU time of the longer span.
    assert "CPU time in the 3.9s since the loop's last tick: " in line
    assert "whole process 5.0s\n" in line


def test_the_watchdogs_reading_belongs_to_one_tick(logger, caplog) -> None:
    clock = _Clock()
    cpu = _Clock(20.0)
    paused = False

    def read_wall() -> float:
        nonlocal paused
        if not paused:
            # The watchdog is paused after its CPU read: the loop ticks, then stalls for 6 s.
            paused = True
            monitor._cpu_at_tick = (1001.0, 21.0, None)
            monitor._last_tick = 1001.0
            clock.now = 1007.0
            cpu.now = 23.0
        # CPU time used after the wall clock was read is not counted either.
        cpu.now += 4.0
        return clock.now

    monitor = LoopLagMonitor(logger, "worker", interval=0.5, stack_after=5.0, cpu_clock=cpu)
    monitor._clock = read_wall
    monitor._cpu_at_tick = (clock.now, cpu.now, None)
    monitor._last_tick = clock.now
    with caplog.at_level(logging.WARNING, logger=logger.name):
        assert monitor.check_stalled() is True

    (line,) = _warnings(caplog)
    # 23.0 and the 4.0 used after the first, discarded wall read, from 21.0 at the tick.
    assert "CPU time in the 6.0s since the loop's last tick: " in line
    assert "loop thread not available, whole process 6.0s\n" in line


@pytest.mark.asyncio
@pytest.mark.parametrize("cpu_used", [0.0, 5.9])
async def test_a_stall_line_gives_the_loop_threads_own_cpu_time(logger, caplog, monkeypatch, cpu_used: float) -> None:
    clock = _Clock()
    thread_cpu = _Clock(20.0)
    monkeypatch.setattr(loop_lag_monitor, "_cpu_seconds", lambda _cpu_clock: thread_cpu.now)
    # The test makes the watchdog's check itself.
    monkeypatch.setattr(LoopLagMonitor, "_watch", lambda _self: None)
    monitor = LoopLagMonitor(logger, "worker", interval=0.01, stack_after=5.0, clock=clock, cpu_clock=_Clock(0.0))
    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor.start()
        try:
            await _yield_to_the_monitor()
            thread_cpu.now += 3.0  # used before the next tick: not part of the stall
            seen = monitor.samples
            assert await until(lambda: monitor.samples > seen)
            clock.now += 6.0
            thread_cpu.now += cpu_used
            assert monitor.check_stalled() is True
        finally:
            monitor.stop()

    (line,) = _warnings(caplog)
    assert f"CPU time in the 6.0s since the loop's last tick: loop thread {cpu_used:.1f}s, whole process 0.0s\n" in line


@pytest.mark.skipif(not hasattr(time, "pthread_getcpuclockid"), reason="no per-thread CPU clock on this platform")
def test_a_threads_cpu_clock_is_read_from_another_thread() -> None:
    clocks: list[int | None] = []
    used: list[float] = []
    ready = threading.Event()
    release = threading.Event()

    def burn_then_wait() -> None:
        clocks.append(loop_lag_monitor._current_thread_cpu_clock())
        while time.thread_time() < 0.05:
            pass
        used.append(time.thread_time())
        ready.set()
        release.wait(30)

    thread = threading.Thread(target=burn_then_wait)
    thread.start()
    try:
        assert ready.wait(30)
        read = loop_lag_monitor._cpu_seconds(clocks[0])
        assert read is not None
        assert read >= used[0]
    finally:
        release.set()
        thread.join()


def test_a_platform_without_thread_cpu_clocks_has_no_reading(monkeypatch) -> None:
    monkeypatch.delattr(time, "pthread_getcpuclockid", raising=False)
    assert loop_lag_monitor._current_thread_cpu_clock() is None
    assert loop_lag_monitor._cpu_seconds(None) is None


def test_a_stall_deep_inside_a_library_still_names_the_code_that_called_it(logger, caplog) -> None:
    clock = _Clock()
    monitor = LoopLagMonitor(logger, "worker", interval=0.5, stack_after=2.0, clock=clock)
    blocked = threading.Event()
    release = threading.Event()

    def library_frame(depth: int) -> None:
        if depth:
            library_frame(depth - 1)
            return
        blocked.set()
        release.wait(5)

    def product_code_that_made_the_call() -> None:
        library_frame(20)  # as many frames as the graph client and its driver put below a provider method

    thread = threading.Thread(target=product_code_that_made_the_call)
    thread.start()
    try:
        assert blocked.wait(5)
        monitor._loop_thread_id = thread.ident
        monitor._last_tick = clock.now
        clock.now += 3.0
        with caplog.at_level(logging.WARNING, logger=logger.name):
            assert monitor.check_stalled() is True
    finally:
        release.set()
        thread.join()

    (warning,) = _warnings(caplog)
    assert "in product_code_that_made_the_call" in warning
    assert "in library_frame" in warning


def test_a_stall_right_after_one_still_being_reported_gets_its_own_stack(logger, caplog, monkeypatch) -> None:
    clock = _Clock()
    monitor = LoopLagMonitor(logger, "worker", interval=0.5, warn_after=1.0, stack_after=2.0, clock=clock)
    monitor._loop_thread_id = threading.get_ident()
    monitor._last_tick = clock.now
    format_stack = loop_lag_monitor.traceback.format_stack

    def format_while_the_loop_ticks(frame, limit=None) -> list[str]:
        # Formatting reads source files: the loop can run again before the watchdog is done with the first stall.
        monitor._last_tick = clock.now
        return format_stack(frame, limit=limit)

    with caplog.at_level(logging.WARNING, logger=logger.name):
        clock.now += 3.0
        with monkeypatch.context() as patched:
            patched.setattr(loop_lag_monitor.traceback, "format_stack", format_while_the_loop_ticks)
            assert monitor.check_stalled() is True
        clock.now += 4.0
        assert monitor.check_stalled() is True
        assert monitor.check_stalled() is False

    assert [re.search(r"has not run for \S+s", w)[0] for w in _warnings(caplog)] == [
        "has not run for 2.5s", "has not run for 3.5s",
    ]


def _wait_until_blocked_in(thread: threading.Thread, code: CodeType) -> None:
    deadline = time.monotonic() + SETTLE_S
    last, still = None, 0
    while time.monotonic() < deadline:
        frame = sys._current_frames().get(thread.ident or 0)
        here = frame.f_lineno if frame is not None and frame.f_code is code else None
        # The same line on many polls: blocked there, not passing through.
        still = still + 1 if here is not None and here == last else 0
        last = here
        if still >= STILL_POLLS:
            return
        time.sleep(POLL_S)
    pytest.fail(f"the thread never blocked in {code.co_qualname}")


def test_a_stall_line_says_where_the_other_threads_are(logger, caplog, monkeypatch) -> None:
    # Threads other tests left running must not push this one's off the list.
    monkeypatch.setattr(loop_lag_monitor, "_OTHER_THREADS", 1000)
    clock = _Clock()
    monitor = LoopLagMonitor(logger, "worker", interval=0.5, stack_after=2.0, clock=clock)
    release = threading.Event()
    held = threading.Lock()
    held.acquire()

    def the_loop() -> None:
        release.wait(SETTLE_S)

    def busy_elsewhere() -> None:
        held.acquire()

    def waiting_for_work() -> None:
        release.wait(SETTLE_S)

    loop_thread = threading.Thread(target=the_loop, daemon=True)
    busy = threading.Thread(target=busy_elsewhere, name="source-connector-id", daemon=True)
    idle = threading.Thread(target=waiting_for_work, daemon=True)
    threads = (loop_thread, busy, idle)
    for thread in threads:
        thread.start()
    try:
        _wait_until_blocked_in(loop_thread, threading.Condition.wait.__code__)
        _wait_until_blocked_in(busy, busy_elsewhere.__code__)
        _wait_until_blocked_in(idle, threading.Condition.wait.__code__)
        monitor._loop_thread_id = loop_thread.ident
        monitor._last_tick = clock.now
        clock.now += 3.0
        with caplog.at_level(logging.WARNING, logger=logger.name):
            assert monitor.check_stalled() is True
    finally:
        release.set()
        held.release()
        for thread in threads:
            thread.join(SETTLE_S)

    # The lateness line is not logged here: the loop never ran again.
    (line,) = _warnings(caplog)
    loop_stack, others = line.split("\nOther threads: ")
    assert "the_loop" in loop_stack
    assert "busy_elsewhere" not in loop_stack
    assert f"{__file__}:" in others
    assert "busy_elsewhere <- " in others
    assert "the_loop" not in others
    assert "waiting_for_work" not in others
    # The thread that writes the line is not one of the others.
    assert "check_stalled" not in others
    assert "source-connector-id" not in line


def test_the_other_threads_listed_are_capped(monkeypatch) -> None:
    monkeypatch.setattr(loop_lag_monitor, "_OTHER_THREADS", 2)
    text = loop_lag_monitor._describe_threads([sys._getframe()] * 3)
    heading, *lines = text.split("\n")
    assert heading == "Other threads: 3 not idle, 0 idle; first 2 shown"
    assert len(lines) == 2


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
    # The loop thread stood still in one call, so its stack is not qualified.
    assert "was running while this stack was read" not in stall_lines[0]


def test_a_stack_read_while_the_loop_thread_moves_says_so(logger, caplog, monkeypatch) -> None:
    clock = _Clock()
    monitor = LoopLagMonitor(logger, "worker", interval=0.5, stack_after=2.0, clock=clock)
    in_first, leave_first, in_second, release = (threading.Event() for _ in range(4))

    def first_step() -> None:
        in_first.set()
        leave_first.wait(5)

    def second_step() -> None:
        in_second.set()
        release.wait(5)

    def two_steps() -> None:
        first_step()
        second_step()

    format_stack = loop_lag_monitor.traceback.format_stack

    def format_while_the_thread_moves(frame, limit=None) -> list[str]:
        lines = format_stack(frame, limit=limit)
        leave_first.set()
        assert in_second.wait(5)
        return lines

    thread = threading.Thread(target=two_steps)
    thread.start()
    try:
        assert in_first.wait(5)
        monitor._loop_thread_id = thread.ident
        monitor._last_tick = clock.now
        clock.now += 3.0
        with monkeypatch.context() as patched, caplog.at_level(logging.WARNING, logger=logger.name):
            patched.setattr(loop_lag_monitor.traceback, "format_stack", format_while_the_thread_moves)
            assert monitor.check_stalled() is True
    finally:
        leave_first.set()
        release.set()
        thread.join()

    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].startswith("Event loop worker has not run for 2.5s")
    stack = warnings[0].split("it is executing:\n")[1]
    assert "first_step" in stack
    assert "\n(The loop thread was running while this stack was read" in stack


class _ScriptedStop:
    """The watchdog's stop event: each wait takes the next scripted time, then it is set."""

    def __init__(self, clock: _Clock, waits: list[float], on_wake=lambda _wake: None) -> None:
        self._clock = clock
        self._waits = waits
        self._on_wake = on_wake
        self._wake = 0

    def wait(self, _timeout: float) -> bool:
        if self._wake == len(self._waits):
            return True
        self._clock.now += self._waits[self._wake]
        self._wake += 1
        self._on_wake(self._wake)
        return False


@pytest.mark.parametrize(
    ("waits", "silent", "late"),
    [
        pytest.param([0.5] * 11, "5.0s", "0.0s", id="only-the-loop-is-blocked"),
        pytest.param([6.0], "5.5s", "5.5s", id="the-whole-process-is-held"),
        pytest.param([0.5, 0.5, 3.0, 0.5, 2.5], "6.5s", "4.5s", id="held-in-two-parts"),
    ],
)
def test_a_stall_says_how_late_the_watchdog_itself_was(logger, caplog, waits, silent, late) -> None:
    clock = _Clock()
    monitor = LoopLagMonitor(logger, "worker", interval=0.5, stack_after=5.0, clock=clock)
    monitor._loop_thread_id = threading.get_ident()
    monitor._last_tick = clock.now
    monitor._stop = _ScriptedStop(clock, waits)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor._watch()

    (line,) = _warnings(caplog)
    assert f"has not run for {silent} (watchdog thread late for {late} of that" in line
    # The parse benchmark takes the stack from after this marker.
    assert "it is executing:\n  File " in line


def test_watchdog_lateness_before_the_last_tick_is_not_counted(logger, caplog) -> None:
    clock = _Clock()
    monitor = LoopLagMonitor(logger, "worker", interval=0.5, stack_after=5.0, clock=clock)
    monitor._loop_thread_id = threading.get_ident()
    monitor._last_tick = clock.now

    def tick_after_the_first_wake(wake: int) -> None:
        if wake == 1:
            monitor._last_tick = clock.now

    # The process is held for 4 s and the loop resumes first; then the loop alone is blocked.
    monitor._stop = _ScriptedStop(clock, [4.0] + [0.5] * 11, tick_after_the_first_wake)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor._watch()

    (line,) = _warnings(caplog)
    assert "has not run for 5.0s (watchdog thread late for 0.0s of that" in line


class _StallReported(logging.Handler):
    """Set once the watchdog has logged a stall."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.seen = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if "has not run for" in record.getMessage():
            self.seen.set()


class _SlowToFinalize:
    """In a reference cycle, so only the garbage collector runs its finalizer, which holds the
    thread until the watchdog has reported the stall (bounded)."""

    def __init__(self, reported: threading.Event) -> None:
        self.me = self
        self.reported = reported

    def __del__(self) -> None:
        self.reported.wait(10)


@pytest.mark.asyncio
@pytest.mark.usefixtures("frozen_heap")
async def test_a_stall_inside_a_garbage_collection_says_so(logger, caplog) -> None:
    monitor = LoopLagMonitor(logger, "worker", interval=0.02, warn_after=10, stack_after=0.1)
    reported = _StallReported()
    logger.addHandler(reported)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor.start()
        try:
            await asyncio.sleep(0.05)
            garbage = _SlowToFinalize(reported.seen)
            del garbage
            gc.collect()
            await asyncio.sleep(0.05)
        finally:
            monitor.stop()
            logger.removeHandler(reported)
            await asyncio.sleep(0)

    assert reported.seen.is_set()

    stall_lines = [w for w in _warnings(caplog) if "has not run for" in w]
    assert len(stall_lines) == 1
    assert "in __del__" in stall_lines[0]
    assert re.search(
        r"\nGarbage collection: generation 2 in progress for \d+\.\ds on the loop's thread$", stall_lines[0]
    )


def test_a_long_collection_that_ended_during_the_stall_is_named() -> None:
    clock = _Clock()
    watch = loop_lag_monitor._CollectorWatch(clock)
    watch.on_gc("start", {"generation": 2})
    clock.now += 6.0
    watch.on_gc("stop", {"generation": 2})
    # A short one right after it must not hide it.
    watch.on_gc("start", {"generation": 0})
    clock.now += 0.01
    watch.on_gc("stop", {"generation": 0})
    clock.now += 0.99

    here = threading.get_ident()
    assert watch.describe(7.0, here) == (
        "none in progress; generation 2 ran for 6.0s on the loop's thread and ended 1.0s ago"
    )
    assert "on another thread" in watch.describe(7.0, here + 1)
    # Over before this stall began: not part of it.
    assert "none of 0.1s or longer ended during this stall" in watch.describe(0.5, here)


def test_a_short_collection_in_progress_does_not_hide_the_long_one_before_it() -> None:
    clock = _Clock()
    watch = loop_lag_monitor._CollectorWatch(clock)
    watch.on_gc("start", {"generation": 2})
    clock.now += 6.0
    watch.on_gc("stop", {"generation": 2})
    clock.now += 1.0
    watch.on_gc("start", {"generation": 0})

    assert watch.describe(7.0, threading.get_ident()) == (
        "generation 0 in progress for 0.0s on the loop's thread; "
        "generation 2 ran for 6.0s on the loop's thread and ended 1.0s ago"
    )


@pytest.mark.asyncio
async def test_the_collector_is_hooked_once_and_only_for_a_watchdog(logger, monkeypatch) -> None:
    watch = loop_lag_monitor._CollectorWatch()
    monkeypatch.setattr(loop_lag_monitor, "_collector", watch)
    monkeypatch.setattr(gc, "callbacks", [])
    for stack_after, hooks in ((None, 0), (5.0, 1), (5.0, 1)):
        monitor = LoopLagMonitor(logger, "worker", stack_after=stack_after)
        monitor.start()
        monitor.stop()
        assert gc.callbacks.count(watch.on_gc) == hooks
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_the_lag_line_shows_what_held_the_loop_in_a_stall_too_short_for_the_stall_report(logger, caplog) -> None:
    monitor = LoopLagMonitor(logger, "worker", interval=0.02, warn_after=0.1, stack_after=30)

    def hold_the_loop() -> None:
        time.sleep(0.5)

    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor.start()
        try:
            await asyncio.sleep(0.05)
            hold_the_loop()
            await asyncio.sleep(0.05)
        finally:
            monitor.stop()
            await asyncio.sleep(0)

    warnings = _warnings(caplog)
    assert not any("has not run for" in w for w in warnings)
    assert any("Event loop worker lagged" in w and "in hold_the_loop" in w for w in warnings)
    assert monitor.stats()["stalls_with_stack"] == 0


@pytest.mark.asyncio
async def test_a_stack_of_an_earlier_stall_is_not_shown_for_a_later_one(logger, caplog) -> None:
    # No watchdog thread, so the only stack there is belongs to a tick long gone.
    monitor = LoopLagMonitor(logger, "worker", interval=0.02, warn_after=0.1, stack_after=None)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor.start()
        try:
            assert monitor._last_tick is not None
            monitor._stall_sample = (monitor._last_tick - 60, 0.2, "earlier_blocking_call")
            await asyncio.sleep(0.05)
            time.sleep(0.25)
            await asyncio.sleep(0.05)
        finally:
            monitor.stop()
            await asyncio.sleep(0)

    lag_lines = [w for w in _warnings(caplog) if "Event loop worker lagged" in w]
    assert lag_lines
    assert all(w.endswith("not slow I/O.") for w in lag_lines)


def test_one_stack_is_kept_per_stall_once_it_passes_the_warning_threshold(logger, caplog) -> None:
    clock = _Clock()
    monitor = LoopLagMonitor(logger, "worker", interval=0.5, warn_after=1.0, stack_after=5.0, clock=clock)
    monitor._loop_thread_id = threading.get_ident()
    monitor._last_tick = clock.now
    with caplog.at_level(logging.WARNING, logger=logger.name):
        clock.now += 1.0
        assert monitor.check_stalled() is False
        assert monitor._stall_sample is None
        clock.now += 1.0
        assert monitor.check_stalled() is False
        first = monitor._stall_sample
        assert first is not None
        assert first[:2] == (1000.0, 1.5)
        clock.now += 1.0
        assert monitor.check_stalled() is False
        assert monitor._stall_sample is first
        # The loop ran, then stalled again: a stack of its own.
        monitor._last_tick = clock.now
        clock.now += 2.0
        assert monitor.check_stalled() is False
        assert monitor._stall_sample is not None
        assert monitor._stall_sample[:2] == (1003.0, 1.5)

    assert _warnings(caplog) == []


async def _yield_to_the_monitor() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_loop_that_runs_again_is_not_reported_as_stalled(logger, caplog, monkeypatch) -> None:
    hold = holdable_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    monitor = LoopLagMonitor(logger, "worker", stack_after=None, clock=loop.time)
    checks: list[bool] = []

    class _CheckedWhileTidied(deque):
        """The watchdog's check lands while the monitor's own late tick drops an old hold."""

        def popleft(self) -> tuple[float, float]:
            checks.append(monitor.check_stalled())
            return super().popleft()

    with caplog.at_level(logging.WARNING, logger=logger.name):
        monitor.start()
        try:
            await _yield_to_the_monitor()
            # Set after start(), so no watchdog thread runs: the only check is the one above.
            monitor.stack_after = 5.0
            now = loop.time()
            monitor._holds = _CheckedWhileTidied([(now - 62.0, now - 61.0)])
            hold(9.0)
            await _yield_to_the_monitor()
        finally:
            monitor.stop()

    assert checks == [False]
    assert monitor.stats()["stalls_with_stack"] == 0
    # The pause itself is still reported, by the late tick.
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "Event loop worker lagged 8.5" in warnings[0]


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


@pytest.mark.asyncio
async def test_the_process_reads_how_much_of_the_last_minute_its_latest_loop_ran_late(logger, monkeypatch) -> None:
    hold = holdable_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    monitor = LoopLagMonitor(logger, "worker", warn_after=100, stack_after=None, clock=loop.time)
    assert process_late_share() == 0.0
    monitor.start()
    try:
        await _yield_to_the_monitor()
        for _ in range(2):  # each tick is due 0.5 s into its hold
            hold(9.5)
            await _yield_to_the_monitor()
        assert process_late_share() == pytest.approx(18 / 60)
        # Another loop's thread asks too. Joined without an await: this loop's clock runs on while it waits.
        asked: list[float] = []
        other = threading.Thread(target=lambda: asked.append(process_late_share()))
        other.start()
        other.join()
        assert asked == [pytest.approx(18 / 60)]
        hold(90.0)  # longer than the minute it is a share of
        await _yield_to_the_monitor()
        assert process_late_share() == pytest.approx(1.0)
        hold(60.4)
        await _yield_to_the_monitor()
        await asyncio.sleep(0.6)
        assert process_late_share() < 1.0
    finally:
        monitor.stop()
    assert process_late_share() == 0.0


@pytest.mark.asyncio
async def test_a_hold_still_going_on_is_part_of_the_late_share(logger, monkeypatch) -> None:
    hold = holdable_loop_time(monkeypatch)
    monitor = LoopLagMonitor(logger, "worker", warn_after=100, stack_after=None, clock=asyncio.get_running_loop().time)
    monitor.start()
    try:
        await _yield_to_the_monitor()
        hold(12.5)
        assert process_late_share() == pytest.approx(12 / 60)
        hold(12)
        assert process_late_share() == pytest.approx(24 / 60)
        await _yield_to_the_monitor()
        assert process_late_share() == pytest.approx(24 / 60)  # closed by the tick, and counted once
    finally:
        monitor.stop()


@pytest.mark.asyncio
async def test_a_closed_loop_leaves_no_late_share_behind(logger, monkeypatch) -> None:
    stale = LoopLagMonitor(logger, "worker", stack_after=None)
    closed = asyncio.new_event_loop()
    closed.close()
    monkeypatch.setattr(stale, "_loop", closed)
    monkeypatch.setattr(stale, "_late", (stale._clock() - 50, ()))
    assert stale.late_share() > 0.8
    monkeypatch.setitem(loop_lag_monitor._monitors, threading.get_ident(), stale)
    assert process_late_share() == 0.0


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
    assert (monitor.warn_after, monitor.stack_after) == (1.0, 2.0)


def test_by_default_a_stall_of_a_few_seconds_logs_its_stack(monkeypatch, logger, caplog) -> None:
    monkeypatch.delenv("INDEXING_LOOP_LAG_WARN_SECONDS", raising=False)
    monkeypatch.delenv("INDEXING_LOOP_STALL_STACK_SECONDS", raising=False)
    monitor = loop_lag_monitor_from_env(logger, "worker")
    assert monitor is not None
    monitor._loop_thread_id = threading.get_ident()
    monitor._last_tick = 1000.0
    due = 1000.0 + monitor.interval

    with caplog.at_level(logging.WARNING, logger=logger.name):
        assert monitor.check_stalled(due + 1.5) is False
        assert monitor.check_stalled(due + 4.0) is True

    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "has not run for 4.0s" in warnings[0]
    assert "test_by_default_a_stall_of_a_few_seconds_logs_its_stack" in warnings[0]
