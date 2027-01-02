"""Event-loop lag monitor.

Every in-flight record shares one worker event loop, so a step that holds the
loop does not look slow itself: every other record's graph, vector and
embedding calls look slow instead. This tells the two apart.

A task on the monitored loop sleeps ``interval`` seconds at a time and
measures how late it wakes. Lateness over ``warn_after`` is logged at WARNING
(at most once per ``warn_every`` seconds, with the count and worst value since
the last line), and the figures are kept for ``/health``.

A sleeping task cannot report a loop that never comes back, so a watchdog
thread also checks how long ago the task last ran. Past ``warn_after`` it takes the
loop thread's stack without logging it, and the lateness line of the same stall
carries it. The thread looks once per ``interval``, so a stall that ends within one
of ``warn_after`` may have no stack. Past ``stack_after`` it
logs what the loop thread is executing at that moment, once per stall: the
frame that is holding the loop. The line also says how late the watchdog itself
was. A blocked loop leaves the watchdog on time; a paused or CPU-starved
process, or a call that keeps the GIL, delays both, and the stack is then only
where the loop was when the watchdog could run again. A garbage collection has
no frame of its own (the stack shows whatever it interrupted, or a finalizer it
runs), so the line ends with what the collector was doing. A thread that moves
while its stack is read can give frames that do not belong together; a note after
the stack then says so. When the loop's frame is harmless, the loop may be waiting
for the GIL, so the line also says where the other threads are.

The line also gives the CPU time used since the last tick, by the loop thread and
by the whole process (every thread). The stack is one sample, and a loop that just
got going again shows a harmless frame. The thread's own figure close to the elapsed
time: it was busy (code on the loop, or a garbage collection it ran). Close to zero:
it was waiting, in a blocking call, for the GIL or for a CPU. That figure is a lower
bound: CPU time used while the watchdog is paused between its CPU and wall clock
reads is left out. The process's figure tells the waits apart. Close
to the elapsed time or above it, code in this process was busy. Close to zero, the loop sat in a blocking call, which the stack then shows, or the
process got no CPU.

Overhead: one wake-up per interval on the loop and one on the thread, and with the
watchdog on, one short callback at the start and end of each garbage collection.

A started monitor is also the answer to "how long was this loop held while my
call was waiting?" (``loop_held_seconds``), which the vector store's slow-call
signal uses so that a held loop does not read as a slow store. One monitor per
loop: a second one started on the same loop replaces the first in that lookup.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import os
import selectors
import sys
import threading
import time
import traceback
from collections import deque
from concurrent.futures import thread as futures_thread
from typing import TYPE_CHECKING, Any, NamedTuple

from app.core.org_context import spawn_detached

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable, Iterable
    from types import FrameType

__all__ = ["LoopLagMonitor", "loop_held_seconds", "loop_lag_monitor_from_env", "process_late_share"]

_DEFAULT_INTERVAL_SECONDS = 0.5
_DEFAULT_WARN_AFTER_SECONDS = 1.0
_DEFAULT_STACK_AFTER_SECONDS = 2.0
_DEFAULT_WARN_EVERY_SECONDS = 10.0
_RECENT_WINDOW_SECONDS = 60.0
# Innermost frames kept. A graph call held inside its driver has about 20 driver and client frames
# below the code that made the call, and that code is what the line has to name.
_STACK_FRAMES = 40
_OTHER_THREADS = 8
_OTHER_THREAD_FRAMES = 4
# A thread whose innermost frame is one of these waits for work, a signal or a socket, without the GIL.
_IDLE_CODE = frozenset({
    threading.Condition.wait.__code__,
    futures_thread._worker.__code__,
    selectors.DefaultSelector.select.__code__,
})
# Ends a logged stack when the loop thread moved while it was read.
_MOVED_NOTE = (
    "(The loop thread was running while this stack was read: the frames may be from different moments "
    "and may not show what held the loop.)"
)
# A tick this late or later is a hold; an earlier one is on time and ends a run of holds.
_LATE_SECONDS = 0.05
# Holds are kept this long for held_since. Ticks are at least an interval apart, so this bounds the deque too.
_HOLDS_HORIZON_SECONDS = 60.0
# A hold this long (and at least four ticks) is a freeze: the late ticks after it, up to a resume, are its backlog.
_FREEZE_MIN_SECONDS = 2.0
# A finished collection shorter than this does not explain a stall and is not kept.
_LONG_COLLECTION_SECONDS = 0.1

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


class _CollectorWatch:
    """What the process's garbage collector is doing, for the watchdog to read from its own thread.

    ``on_gc`` runs inside a collection, on whichever thread triggered it, so it takes no lock: it
    only replaces whole tuples.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        # (generation, thread id, started)
        self._running: tuple[int, int, float] | None = None
        # (generation, thread id, started, ended) of the last long one
        self._last_long: tuple[int, int, float, float] | None = None

    def install(self) -> None:
        """Hook into the collector, once per process. Never removed: taking a callback out while a
        collection walks the list can make it skip another one's."""
        with _monitors_lock:
            if self.on_gc not in gc.callbacks:
                gc.callbacks.append(self.on_gc)

    def on_gc(self, phase: str, info: dict[str, int]) -> None:
        now = self._clock()
        if phase == "start":
            self._running = (info["generation"], threading.get_ident(), now)
            return
        running = self._running
        if running is None:
            return
        if now - running[2] >= _LONG_COLLECTION_SECONDS:
            # Before _running is cleared, so a reader between the two never misses it.
            self._last_long = (*running, now)
        self._running = None

    def describe(self, stalled_for: float, loop_thread_id: int | None) -> str:
        """The collector's part in a stall that has lasted *stalled_for* seconds."""
        running = self._running
        last = self._last_long
        now = self._clock()

        def where(thread_id: int) -> str:
            return "the loop's thread" if thread_id == loop_thread_id else "another thread"

        parts = []
        if running is not None:
            generation, thread_id, started = running
            parts.append(f"generation {generation} in progress for {now - started:.1f}s on {where(thread_id)}")
        else:
            parts.append("none in progress")
        # Said beside one in progress too: a short collection that has just begun must not hide the long one before it.
        if last is not None and last[3] >= now - stalled_for:
            generation, thread_id, started, ended = last
            parts.append(
                f"generation {generation} ran for {ended - started:.1f}s on {where(thread_id)} "
                f"and ended {now - ended:.1f}s ago"
            )
        elif running is None:
            parts.append(f"none of {_LONG_COLLECTION_SECONDS}s or longer ended during this stall")
        return "; ".join(parts)


_collector = _CollectorWatch()


def _describe_threads(frames: Iterable[FrameType]) -> str:
    """Where each thread is, innermost frame first, idle ones only counted.

    Code locations only: a thread's name can hold a connector's id.
    """
    lines: list[str] = []
    idle = 0
    for top in frames:
        if top.f_code in _IDLE_CODE:
            idle += 1
            continue
        calls: list[str] = []
        frame: FrameType | None = top
        while frame is not None and len(calls) < _OTHER_THREAD_FRAMES:
            calls.append(f"{frame.f_code.co_filename}:{frame.f_lineno} {frame.f_code.co_name}")
            frame = frame.f_back
        lines.append("  " + " <- ".join(calls))
    heading = f"Other threads: {len(lines)} not idle, {idle} idle"
    if len(lines) > _OTHER_THREADS:
        heading += f"; first {_OTHER_THREADS} shown"
    return "\n".join([heading, *lines[:_OTHER_THREADS]])


class _Reading(NamedTuple):
    """The watchdog's clocks, all belonging to one tick."""

    now: float
    # The loop's last tick, and that tick again with the process's and the loop thread's CPU time then.
    tick: float | None
    cpu_at_tick: tuple[float, float, float | None] | None
    process_cpu: float
    thread_cpu: float | None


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
        cpu_clock: Callable[[], float] = time.process_time,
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
        self._cpu_clock = cpu_clock

        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread_id: int | None = None
        self._watchdog: threading.Thread | None = None
        self._stop = threading.Event()

        # Written by the loop task, read by the watchdog and /health. Plain
        # attribute writes are atomic under the GIL.
        self._last_tick: float | None = None
        # The CPU time used at a tick, with that tick's time, so it is never paired with another tick.
        # Written right before _last_tick.
        self._cpu_at_tick: tuple[float, float, float | None] | None = None
        self._thread_cpu_clock: int | None = None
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
        # Watchdog only: the tick of the last stall whose stack was logged. A stall is over once there is a newer
        # tick, so nothing has to be reset, and a report still being written cannot hide the next stall.
        self._reported_tick: float | None = None
        # Written by the watchdog: (the tick the stall follows, seconds late when read, stack). The tick
        # says which stall it is of, so one stored after its stall ended is never shown for the next.
        self._stall_sample: tuple[float, float, str] | None = None
        # Loop thread only: the sample of the stall that the current tick ended.
        self._ended_stall: tuple[float, float, str] | None = None
        # Loop thread only: when the sleeping tick is due (None while awake), and the late
        # wake-ups as (due, woke) pairs, oldest first.
        self._due: float | None = None
        self._holds: deque[tuple[float, float]] = deque()
        # The same two for any thread: replaced as one, so a hold is never read both open and closed.
        self._late: tuple[float | None, tuple[tuple[float, float], ...]] = (None, ())
        self._freeze_seconds = max(4 * interval, _FREEZE_MIN_SECONDS)
        # Bumped by start(): a task cancelled by an earlier stop() must not unregister a restarted monitor.
        self._generation = 0

    # -- lifecycle -------------------------------------------------------

    def start(self) -> asyncio.Task[None]:
        """Start on the running loop; call from that loop (e.g. ``call_soon``)."""
        self._loop = asyncio.get_running_loop()
        self._loop_thread_id = threading.get_ident()
        self._stop.clear()
        self._thread_cpu_clock = _current_thread_cpu_clock()
        self._mark_tick(self._clock())
        self._due = None
        self._holds.clear()
        self._late = (None, ())
        self._generation += 1
        with _monitors_lock:
            _monitors[self._loop_thread_id] = self
        self._task = spawn_detached(self._run(self._generation), name=f"loop-lag-monitor:{self.name}")
        if self.stack_after is not None and self.stack_after > 0:
            _collector.install()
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

    def _mark_tick(self, now: float) -> None:
        self._cpu_at_tick = (now, self._cpu_clock(), _cpu_seconds(self._thread_cpu_clock))
        self._last_tick = now

    def _read(self, now: float | None = None) -> _Reading:
        """This thread's readings, for *now* when it is given.

        It can be paused between any two of them. CPU time before the wall clock: none used after the wall
        read is counted. A tick made meanwhile: all are read again, so they belong to the tick they are
        measured from. Ticks are an interval apart, so this ends.
        """
        while True:
            tick = self._last_tick
            process_cpu = self._cpu_clock()
            thread_cpu = _cpu_seconds(self._thread_cpu_clock)
            read_at = self._clock() if now is None else now
            reading = _Reading(read_at, tick, self._cpu_at_tick, process_cpu, thread_cpu)
            if self._last_tick == tick:
                return reading

    async def _run(self, generation: int) -> None:
        try:
            while not self._stop.is_set():
                self._due = self._clock() + self.interval
                self._late = (self._due, tuple(self._holds))
                await asyncio.sleep(self.interval)
                now = self._clock()
                stalled_after = self._last_tick
                # First: until it is set, the watchdog takes this running loop for a stalled one and logs this frame.
                self._mark_tick(now)
                sample = self._stall_sample
                self._ended_stall = sample if sample is not None and sample[0] == stalled_after else None
                lag = max(0.0, now - self._due)
                # Recorded and closed with no await in between, so held_since never counts this hold twice.
                if lag >= _LATE_SECONDS:
                    self._holds.append((self._due, now))
                while self._holds and self._holds[0][1] < now - _HOLDS_HORIZON_SECONDS:
                    self._holds.popleft()
                self._due = None
                self._late = (None, tuple(self._holds))
                self.observe(lag, now)
        finally:
            if generation == self._generation:
                self._unregister()

    def late_share(self) -> float:
        """The share of the last minute this loop ran late, with the hold still going on. Safe from any thread."""
        due, holds = self._late
        now = self._clock()
        since = now - _HOLDS_HORIZON_SECONDS
        late = sum(woke - max(start, since) for start, woke in holds if woke > since)
        if due is not None and now - due >= _LATE_SECONDS:
            late += now - max(due, since)
        return min(1.0, late / _HOLDS_HORIZON_SECONDS)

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
        executing = ""
        if self._ended_stall is not None:
            _, held_for, stack = self._ended_stall
            executing = f" After {held_for:.2f}s its thread was executing:\n{stack}"
        self.logger.warning(
            "Event loop %s lagged %.2fs (worst %.2fs over %d late wake-up(s) "
            "since the last report; threshold %.2fs). Everything on this loop "
            "was stalled that long; look for blocking work, not slow I/O.%s",
            self.name,
            lag,
            self._pending_max,
            self._pending_count,
            self.warn_after,
            executing,
        )
        self._last_warned = now
        self._pending_count = 0
        self._pending_max = 0.0

    def check_stalled(
        self, now: float | None = None, *, watchdog_late: float = 0.0, reading: _Reading | None = None,
    ) -> bool:
        """Log the loop thread's stack, and where the other threads are, if the loop has not run for ``stack_after``.

        *watchdog_late* is how much of that time the watchdog thread was overdue too.
        Past ``warn_after`` it also keeps one stack per stall, for the line ``observe`` logs when the loop runs again.
        Returns True when a stack was logged. Called by the watchdog thread, with its own *reading*.
        """
        reading = self._read(now) if reading is None else reading
        last_tick, at_tick = reading.tick, reading.cpu_at_tick
        # CPU time of a later tick: the loop is running, and about to say so.
        if self.stack_after is None or last_tick is None or (at_tick is not None and at_tick[0] > last_tick):
            return False
        silent_for = reading.now - last_tick - self.interval
        stalled = silent_for >= self.stack_after and self._reported_tick != last_tick
        sample = self._stall_sample
        unsampled = silent_for >= self.warn_after and (sample is None or sample[0] != last_tick)
        if not stalled and not unsampled:
            return False
        # Read before the stack is formatted: that reads source files, and the collection may end meanwhile.
        collector = _collector.describe(silent_for, self._loop_thread_id)
        # Before the loop's stack: frames are live, and formatting that one reads source files, which lets threads move on.
        others = self._other_threads()
        stack = self._loop_stack()
        if unsampled:
            self._stall_sample = (last_tick, silent_for, stack)
        if not stalled:
            return False
        self._reported_tick = last_tick
        self.stalls += 1
        self.logger.warning(
            "Event loop %s has not run for %.1fs (watchdog thread late for %.1fs of that: "
            "near zero, the loop alone was blocked; near all of it, the whole process was "
            "paused, short of CPU or held by a call that keeps the GIL, and the stack may not show the cause); "
            "it is executing:\n%s\n%s\nCPU time in the %.1fs since the loop's last tick: %s\nGarbage collection: %s",
            self.name,
            silent_for,
            watchdog_late,
            stack,
            others,
            reading.now - last_tick,
            self._cpu_used(reading),
            collector,
        )
        return True

    def _cpu_used(self, reading: _Reading) -> str:
        """CPU time used since the tick of *reading*, for the stall line."""
        at_tick = reading.cpu_at_tick
        if at_tick is None or at_tick[0] != reading.tick:
            return "not available"
        _, process_cpu, thread_cpu = at_tick
        thread = (
            f"{reading.thread_cpu - thread_cpu:.1f}s"
            if reading.thread_cpu is not None and thread_cpu is not None
            else "not available"
        )
        return f"loop thread {thread}, whole process {reading.process_cpu - process_cpu:.1f}s"

    def _loop_frame(self) -> FrameType | None:
        """The frame the loop thread is in now; ``None`` when there is no such thread."""
        return sys._current_frames().get(self._loop_thread_id) if self._loop_thread_id else None

    def _other_threads(self) -> str:
        """Where every thread but the loop's and this one is."""
        frames = sys._current_frames()
        # Our own frame holds this dict: left in, the cycle would keep every thread's locals alive until a collection.
        frames.pop(threading.get_ident(), None)
        if self._loop_thread_id is not None:
            frames.pop(self._loop_thread_id, None)
        return _describe_threads(frames.values())

    def _loop_stack(self) -> str:
        """What the loop thread is executing right now, with a note when it moved meanwhile."""
        frame = self._loop_frame()
        if frame is None:
            return "<loop thread not found>"
        # The loop thread is not paused while its stack is read. Holding *frame* keeps its identity unique.
        position = frame.f_lasti
        stack = "".join(traceback.format_stack(frame, limit=_STACK_FRAMES)).rstrip()
        if self._loop_frame() is not frame or frame.f_lasti != position:
            stack = f"{stack}\n{_MOVED_NOTE}"
        return stack

    def _watch(self) -> None:
        tick = self._last_tick
        late = 0.0
        due = self._clock() + self.interval
        while not self._stop.wait(self.interval):
            with contextlib.suppress(Exception):
                reading = self._read()
                now = reading.now
                if reading.tick != tick:
                    tick = reading.tick
                    late = 0.0
                if tick is not None:
                    # Summed over the stall's wake-ups, and counted from where silent_for starts, so it is a part of it.
                    late += max(0.0, now - max(due, tick + self.interval))
                self.check_stalled(watchdog_late=late, reading=reading)
            due = self._clock() + self.interval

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


def process_late_share() -> float:
    """The share of the last minute the latest of this process's monitored loops ran late; ``0.0`` when none is monitored.
    Safe from any thread. A process short of CPU shows here first: its loops wake late whatever they wait for."""
    with _monitors_lock:
        monitors = list(_monitors.values())
    # A loop that ended without stopping its monitor would look like one that is held for good.
    return max((m.late_share() for m in monitors if m._loop is not None and m._loop.is_running()), default=0.0)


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
