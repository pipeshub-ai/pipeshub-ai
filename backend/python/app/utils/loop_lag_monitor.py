"""Event-loop lag monitor.

Every in-flight record shares one worker event loop, so a step that holds the
loop does not look slow itself: every other record's graph, vector and
embedding calls look slow instead. This tells the two apart.

A task on the monitored loop sleeps ``interval`` seconds at a time and
measures how late it wakes. Lateness over ``warn_after`` is logged at WARNING
(at most once per ``warn_every`` seconds, with the count and worst value since
the last line), and the figures are kept for ``/health``.

A sleeping task cannot report a loop that never comes back, so a watchdog
thread also checks how long ago the task last ran. Past ``stack_after`` it
logs what the loop thread is executing at that moment, once per stall: the
frame that is holding the loop. That is one sample, and a loop that just got going
again shows a harmless frame, so the line also gives the CPU time the loop thread
used since its last tick. Close to the elapsed time: the thread was busy (code on
the loop, or a garbage collection it ran). Close to zero: it was waiting, in a
blocking call, for the GIL or for a CPU. The figure is a lower bound: CPU time used while
the reading thread is itself paused between its CPU and wall clock reads is left out.

Overhead: one wake-up per interval on the loop and one on the thread, each with
one CPU clock read.

A started monitor is also the answer to "how long was this loop held while my
call was waiting?" (``loop_held_seconds``), which the vector store's slow-call
signal uses so that a held loop does not read as a slow store. One monitor per
loop: a second one started on the same loop replaces the first in that lookup.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import threading
import time
import traceback
from collections import deque
from typing import TYPE_CHECKING, Any

from app.core.org_context import spawn_detached

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable

__all__ = ["LoopLagMonitor", "loop_held_seconds", "loop_lag_monitor_from_env"]

_DEFAULT_INTERVAL_SECONDS = 0.5
_DEFAULT_WARN_AFTER_SECONDS = 1.0
_DEFAULT_STACK_AFTER_SECONDS = 5.0
_DEFAULT_WARN_EVERY_SECONDS = 10.0
_RECENT_WINDOW_SECONDS = 60.0
_STACK_FRAMES = 12
# A tick this late or later is a hold; an earlier one is on time and ends a run of holds.
_LATE_SECONDS = 0.05
# Holds are kept this long for held_since. Ticks are at least an interval apart, so this bounds the deque too.
_HOLDS_HORIZON_SECONDS = 60.0
# A hold this long (and at least four ticks) is a freeze: the late ticks after it, up to a resume, are its backlog.
_FREEZE_MIN_SECONDS = 2.0

# The started monitor of each loop thread (one loop per thread).
_monitors: dict[int, LoopLagMonitor] = {}
_monitors_lock = threading.Lock()


def _env_seconds(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _current_thread_cpu_clock() -> int | None:
    """The calling thread's CPU clock, readable from any thread; ``None`` where the platform has none.

    Taken by the thread itself: asking for the clock of a thread that has exited can crash the process,
    while reading a clock taken earlier only raises ``OSError``.
    """
    try:
        return time.pthread_getcpuclockid(threading.get_ident())
    except (AttributeError, OSError):
        return None


def _cpu_seconds(cpu_clock: int | None) -> float | None:
    """CPU time used so far by the thread of *cpu_clock*; ``None`` when it cannot be read."""
    if cpu_clock is None:
        return None
    try:
        return time.clock_gettime(cpu_clock)
    except OSError:
        return None


class LoopLagMonitor:
    """Measures scheduling delay on one event loop."""

    def __init__(
        self,
        logger: logging.Logger,
        name: str,
        *,
        interval: float = _DEFAULT_INTERVAL_SECONDS,
        warn_after: float = _DEFAULT_WARN_AFTER_SECONDS,
        stack_after: float | None = _DEFAULT_STACK_AFTER_SECONDS,
        warn_every: float = _DEFAULT_WARN_EVERY_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if interval <= 0:
            raise ValueError(f"interval must be > 0, got {interval}")
        self.logger = logger
        self.name = name
        self.interval = interval
        self.warn_after = warn_after
        self.stack_after = stack_after
        self.warn_every = warn_every
        self._clock = clock

        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread_id: int | None = None
        self._watchdog: threading.Thread | None = None
        self._stop = threading.Event()

        # Written by the loop task, read by the watchdog and /health. Plain
        # attribute writes are atomic under the GIL.
        self._cpu_clock: int | None = None
        # The last tick: its time and the loop thread's CPU time then. One value, so the watchdog never
        # pairs the time of one tick with the CPU time of another.
        self._tick: tuple[float, float | None] | None = None
        self.samples = 0
        self.last_lag = 0.0
        self.max_lag = 0.0
        self.lag_events = 0
        self.stalls = 0
        self._recent_max = 0.0
        self._recent_since = clock()
        self._pending_count = 0
        self._pending_max = 0.0
        self._last_warned: float | None = None
        self._stall_reported = False
        # Loop thread only: when the sleeping tick is due (None while awake), and the late
        # wake-ups as (due, woke) pairs, oldest first.
        self._due: float | None = None
        self._holds: deque[tuple[float, float]] = deque()
        self._freeze_seconds = max(4 * interval, _FREEZE_MIN_SECONDS)
        # Bumped by start(): a task cancelled by an earlier stop() must not unregister a restarted monitor.
        self._generation = 0

    # -- lifecycle -------------------------------------------------------

    def start(self) -> asyncio.Task[None]:
        """Start on the running loop; call from that loop (e.g. ``call_soon``)."""
        self._loop = asyncio.get_running_loop()
        self._loop_thread_id = threading.get_ident()
        self._stop.clear()
        self._cpu_clock = _current_thread_cpu_clock()
        self._tick = (self._clock(), _cpu_seconds(self._cpu_clock))
        self._due = None
        self._holds.clear()
        self._generation += 1
        with _monitors_lock:
            _monitors[self._loop_thread_id] = self
        self._task = spawn_detached(self._run(self._generation), name=f"loop-lag-monitor:{self.name}")
        if self.stack_after is not None and self.stack_after > 0:
            self._watchdog = threading.Thread(
                target=self._watch,
                name=f"loop-lag-watchdog:{self.name}",
                daemon=True,
            )
            self._watchdog.start()
        return self._task

    def stop(self) -> None:
        """Stop the watchdog and cancel the task. Safe from any thread."""
        self._stop.set()
        self._unregister()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            # RuntimeError: the loop is already closed and the task went with it.
            with contextlib.suppress(RuntimeError):
                task.get_loop().call_soon_threadsafe(task.cancel)

    # -- measurement -----------------------------------------------------

    def _unregister(self) -> None:
        with _monitors_lock:
            if self._loop_thread_id is not None and _monitors.get(self._loop_thread_id) is self:
                del _monitors[self._loop_thread_id]

    async def _run(self, generation: int) -> None:
        try:
            while not self._stop.is_set():
                self._due = self._clock() + self.interval
                await asyncio.sleep(self.interval)
                now = self._clock()
                lag = max(0.0, now - self._due)
                # Recorded and closed with no await in between, so held_since never counts this hold twice.
                if lag >= _LATE_SECONDS:
                    self._holds.append((self._due, now))
                while self._holds and self._holds[0][1] < now - _HOLDS_HORIZON_SECONDS:
                    self._holds.popleft()
                self._due = None
                self._tick = (now, _cpu_seconds(self._cpu_clock))
                # The loop ran again, so the next stall gets its own stack.
                self._stall_reported = False
                self.observe(lag, now)
        finally:
            if generation == self._generation:
                self._unregister()

    def held_since(self, start: float, now: float | None = None) -> float:
        """How long the loop held up, after *start*, a call that resumes at *now*.

        A call waiting on one answer is delayed by the loop only at its resume, by the hold in
        progress when the answer came: the one still open, or the one this monitor closed within an
        interval of *now*. An earlier hold, followed by on-time ticks, overlapped the wait itself.
        After a freeze (one hold of ``_freeze_seconds`` or more) the tasks it held back run first,
        so the call resumes behind them: then the whole run of late ticks since the freeze counts.
        Call on the loop's thread. Under-reads a hold by up to ``interval`` and misses one that ends
        before a tick is due.
        """
        now = self._clock() if now is None else now
        held = self._last_hold(start, now)
        run = self._late_run(start, now)
        if run and max(run) >= self._freeze_seconds:
            held = max(held, sum(run))
        return held

    def _last_hold(self, start: float, now: float) -> float:
        held = 0.0
        due = self._due
        if due is not None and now > due:
            # The loop may resume a call before this monitor's own late tick has run.
            held = now - max(due, start)
        for due, woke in reversed(self._holds):
            if woke <= start or woke < now - self.interval:
                break
            held = max(held, woke - max(due, start))
        return max(0.0, held)

    def _late_run(self, start: float, now: float) -> list[float]:
        """The back-to-back late ticks ending at *now*, newest first, each clipped to *start*."""
        run: list[float] = []
        due = self._due
        # The due time of the tick after the one being looked at; a hold right before it woke an interval earlier.
        following = now if due is None else due
        if due is not None and now - due >= _LATE_SECONDS:
            run.append(now - max(due, start))
        for due, woke in reversed(self._holds):
            if woke <= start or following - woke >= 1.5 * self.interval:
                break
            run.append(woke - max(due, start))
            following = due
        return run

    def observe(self, lag: float, now: float | None = None) -> None:
        """Record one lateness sample (seconds the loop woke us late)."""
        now = self._clock() if now is None else now
        self.samples += 1
        self.last_lag = lag
        if lag > self.max_lag:
            self.max_lag = lag
        if now - self._recent_since >= _RECENT_WINDOW_SECONDS:
            self._recent_max = 0.0
            self._recent_since = now
        if lag > self._recent_max:
            self._recent_max = lag
        if lag < self.warn_after:
            return
        self.lag_events += 1
        self._pending_count += 1
        if lag > self._pending_max:
            self._pending_max = lag
        if self._last_warned is not None and now - self._last_warned < self.warn_every:
            return
        self.logger.warning(
            "Event loop %s lagged %.2fs (worst %.2fs over %d late wake-up(s) "
            "since the last report; threshold %.2fs). Everything on this loop "
            "was stalled that long; look for blocking work, not slow I/O.",
            self.name,
            lag,
            self._pending_max,
            self._pending_count,
            self.warn_after,
        )
        self._last_warned = now
        self._pending_count = 0
        self._pending_max = 0.0

    def check_stalled(self, now: float | None = None) -> bool:
        """Log the loop thread's stack and CPU time if the loop has not run for ``stack_after``.

        Returns True when a stack was logged. Called by the watchdog thread.
        """
        # This thread can be paused between any two reads. CPU time before the wall clock: none used after
        # the wall read is counted. A tick made meanwhile: both are read again, so they belong to the tick
        # they are measured from. Ticks are an interval apart, so this ends.
        given_now = now
        while True:
            tick = self._tick
            cpu_now = _cpu_seconds(self._cpu_clock)
            now = self._clock() if given_now is None else given_now
            if self._tick is tick:
                break
        if self.stack_after is None or tick is None:
            return False
        last_tick, cpu_at_tick = tick
        silent_for = now - last_tick - self.interval
        if silent_for < self.stack_after or self._stall_reported:
            return False
        self._stall_reported = True
        self.stalls += 1
        cpu_used = (
            f"its thread used {cpu_now - cpu_at_tick:.1f}s of CPU in the {now - last_tick:.1f}s since its last tick"
            if cpu_now is not None and cpu_at_tick is not None
            else "the CPU time of its thread is not available"
        )
        frame = sys._current_frames().get(self._loop_thread_id) if self._loop_thread_id else None
        stack = (
            "".join(traceback.format_stack(frame, limit=_STACK_FRAMES)).rstrip()
            if frame is not None
            else "<loop thread not found>"
        )
        self.logger.warning(
            "Event loop %s has not run for %.1fs (%s); it is executing:\n%s",
            self.name,
            silent_for,
            cpu_used,
            stack,
        )
        return True

    def _watch(self) -> None:
        while not self._stop.wait(self.interval):
            with contextlib.suppress(Exception):
                self.check_stalled()

    def stats(self) -> dict[str, Any]:
        return {
            "interval_s": self.interval,
            "warn_after_s": self.warn_after,
            "samples": self.samples,
            "last_lag_s": round(self.last_lag, 3),
            "max_lag_recent_s": round(self._recent_max, 3),
            "max_lag_s": round(self.max_lag, 3),
            "late_wakeups": self.lag_events,
            "stalls_with_stack": self.stalls,
        }


def loop_held_seconds(since: float) -> float:
    """``held_since(since)`` of the running loop's monitor; ``0.0`` when the loop has none.

    *since* is on the monitor's clock (``time.monotonic`` unless a test gave it another).
    """
    monitor = _monitors.get(threading.get_ident())
    if monitor is None:
        return 0.0
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return 0.0
    # An entry left by a loop that closed without stopping its monitor: its open hold would grow forever.
    if monitor._loop is not loop:
        return 0.0
    return monitor.held_since(since)


def loop_lag_monitor_from_env(logger: logging.Logger, name: str) -> LoopLagMonitor | None:
    """Monitor configured from env; ``None`` when ``INDEXING_LOOP_LAG_WARN_SECONDS=0``."""
    warn_after = _env_seconds("INDEXING_LOOP_LAG_WARN_SECONDS", _DEFAULT_WARN_AFTER_SECONDS)
    if warn_after == 0:
        return None
    stack_after = _env_seconds("INDEXING_LOOP_STALL_STACK_SECONDS", _DEFAULT_STACK_AFTER_SECONDS)
    return LoopLagMonitor(
        logger,
        name,
        warn_after=warn_after,
        stack_after=stack_after or None,
    )
