"""Caps that hold across event loops: a counting semaphore, and two byte gates built the same way.

An ``asyncio.Semaphore`` binds to one loop, so a cap built from them multiplies with the loops
that call it (the server loop and the worker loop here; each service's own loops elsewhere).
These are guarded by a thread lock, and waiters on any loop are served in arrival order.

``ByteBudget`` bounds the bytes a process holds in vector buffers, and ``WireSlots`` the bytes a flush
needs while a store serialises it. Both are first come, first served, and a request larger than the whole
limit is granted alone, when nothing else is held, so it never waits forever.
"""

import asyncio
import contextlib
import logging
import threading
import time
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import NamedTuple

from app.utils.error_class import log_failure

logger = logging.getLogger(__name__)


#: However many others wait, one waiter that lets them go first gets a permit after this long.
LAST_WAITS_AT_MOST_S = 10.0


class SlotTimings(NamedTuple):
    acquired: int
    released: int
    wait_s: float
    hold_s: float


class CrossLoopSemaphore:
    def __init__(self, value: int) -> None:
        super().__init__()
        if value < 1:
            raise ValueError("a semaphore needs at least one permit")
        self._limit = value
        self._free = value
        self._lock = threading.Lock()
        self._waiters: deque[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = deque()
        self._later: deque[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = deque()  # served when no other waits
        self._passed_over_since = 0.0  # when the first of them came, or one of them last got a permit
        # Totals for slot(): wait against hold time tells this cap binding apart from a slow provider.
        self._acquired = 0
        self._released = 0
        self._wait_s = 0.0
        self._hold_s = 0.0

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_use(self) -> int:
        with self._lock:
            return self._limit - self._free

    @property
    def waiting(self) -> int:
        with self._lock:
            return len(self._waiters) + len(self._later)

    async def acquire(self, *, last: bool = False) -> None:
        """Take a permit, in the order asked. ``last`` lets every waiter without it go first, for ``LAST_WAITS_AT_MOST_S``."""
        loop = asyncio.get_running_loop()
        queue = self._later if last else self._waiters
        with self._lock:
            if self._free > 0 and not self._waiters and not (last and self._later):
                self._free -= 1
                return
            future: asyncio.Future[None] = loop.create_future()
            if last and not self._later:
                self._passed_over_since = time.monotonic()
            queue.append((loop, future))
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                # Granted in the same instant we were cancelled: the permit is ours to return.
                self.release()
            else:
                # Not found: already handed a permit, and _grant sees the cancellation and passes it on.
                with self._lock, contextlib.suppress(ValueError):
                    queue.remove((loop, future))
            raise

    def release(self) -> None:
        with self._lock:
            if self._free >= self._limit:
                raise ValueError("released more permits than were acquired")
            self._free += 1
            self._wake_locked()

    def _wake_locked(self) -> None:
        """Hand free permits to waiters, oldest first, those that asked to be last after all others (the lock is held)."""
        while self._free > 0 and (self._waiters or self._later):
            now = time.monotonic()
            overdue = self._later and now - self._passed_over_since >= LAST_WAITS_AT_MOST_S
            queue = self._later if overdue or not self._waiters else self._waiters
            if queue is self._later:
                self._passed_over_since = now
            loop, future = queue.popleft()
            try:
                loop.call_soon_threadsafe(self._grant, future)
            except RuntimeError:
                continue  # that waiter's loop has closed; it will never resume
            self._free -= 1

    def set_limit(self, value: int) -> None:
        """Change the number of permits. Growing wakes waiters at once; shrinking takes effect as permits are returned
        (a permit in use is never taken back, so ``in_use`` can exceed the new limit until it drains)."""
        if value < 1:
            raise ValueError("a semaphore needs at least one permit")
        with self._lock:
            self._free += value - self._limit
            self._limit = value
            self._wake_locked()

    def _grant(self, future: asyncio.Future[None]) -> None:
        if future.cancelled():
            self.release()
        else:
            future.set_result(None)

    def timings(self) -> SlotTimings:
        """Permits granted and returned through ``slot()``, and the seconds spent waiting for and
        holding them (hold time grows only when a permit is returned)."""
        with self._lock:
            return SlotTimings(self._acquired, self._released, self._wait_s, self._hold_s)

    @asynccontextmanager
    async def slot(self, *, last: bool = False) -> AsyncGenerator[None, None]:
        asked = time.perf_counter()
        await self.acquire(last=last)
        granted = time.perf_counter()
        with self._lock:
            self._acquired += 1
            self._wait_s += granted - asked
        try:
            yield
        finally:
            self.release()
            with self._lock:
                self._released += 1
                self._hold_s += time.perf_counter() - granted


class CallSlots(CrossLoopSemaphore):
    """The cap on model calls in flight, and beside it the cap on the jobs that make them one after another (``jobs``): as many
    jobs work as calls may be in flight, so the two limits move together."""

    def __init__(self, value: int) -> None:
        super().__init__(value)
        self.jobs = CrossLoopSemaphore(value)

    def set_limit(self, value: int) -> None:
        super().set_limit(value)
        self.jobs.set_limit(value)


class _ByteGate:
    """A byte counter with a limit, shared by threads and loops, granting waiters strictly in arrival order.

    A request fits when ``in_use + n <= limit``; one larger than the limit fits only when nothing is in use.
    The grant is counted under the lock when it is decided, so a waiter that is cancelled afterwards (or whose
    loop has closed) hands the bytes back instead of leaking them.
    """

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("a byte gate needs a positive limit")
        self._limit = limit
        self._used = 0
        self._high_water = 0
        self._lock = threading.Lock()
        self._waiters: deque[tuple[asyncio.AbstractEventLoop, asyncio.Future[int], int]] = deque()
        self._pending: dict[asyncio.Future[int], tuple[asyncio.AbstractEventLoop, int]] = {}  # granted, delivery not yet run

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def waiting(self) -> int:
        with self._lock:
            return len(self._waiters)

    @property
    def high_water(self) -> int:
        with self._lock:
            return self._high_water

    def _fits(self, n: int) -> bool:
        return self._used + n <= self._limit or self._used == 0

    def _take_locked(self, n: int) -> None:
        self._used += n
        self._high_water = max(self._high_water, self._used)

    def _on_waiting(self) -> None:
        """Called, outside the lock, when a request has to wait."""

    def _on_grants_left_waiters(self) -> None:
        """Called, outside the lock, after a grant that left others waiting."""

    async def _acquire(self, n: int) -> None:
        if n < 0:
            raise ValueError("cannot take a negative number of bytes")
        if n == 0:
            return
        loop = asyncio.get_running_loop()
        self._reclaim_closed()
        with self._lock:
            if not self._waiters and self._fits(n):
                self._take_locked(n)
                return
            future: asyncio.Future[int] = loop.create_future()
            entry = (loop, future, n)
            self._waiters.append(entry)
        try:
            self._on_waiting()  # inside the try: a listener that raises (even CancelledError) must not leave this waiter queued
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                self._give(n)  # granted in the same instant we were cancelled: the bytes are ours to return
            else:
                queued = True
                with self._lock:
                    try:
                        self._waiters.remove(entry)
                    except ValueError:
                        queued = False  # already granted: the bytes are charged and the delivery is scheduled
                    head_moved = bool(self._waiters)
                if not queued:
                    future.cancel()  # the delivery then sees a cancelled future and gives the bytes back
                if head_moved:
                    self._grant_waiters()  # the head may have been the one that did not fit
            raise

    def _give(self, n: int) -> None:
        if n <= 0:
            return
        with self._lock:
            if n > self._used:
                raise ValueError("returned more bytes than were taken")
            self._used -= n
        self._grant_waiters()

    def _sweep_closed_locked(self) -> int:
        """Take back grants whose loop closed before it ran their delivery: that waiter will never resume. Lock held."""
        freed = 0
        for future, (loop, n) in list(self._pending.items()):
            if loop.is_closed():
                del self._pending[future]
                self._used -= n
                freed += n
        return freed

    def _reclaim_closed(self) -> None:
        with self._lock:
            freed = self._sweep_closed_locked()
        if freed:
            self._grant_waiters()

    def _grant_waiters(self) -> None:
        granted: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[int], int]] = []
        with self._lock:
            self._sweep_closed_locked()
            while self._waiters:
                loop, future, n = self._waiters[0]
                if future.cancelled():
                    self._waiters.popleft()
                    continue
                if not self._fits(n):
                    break
                self._waiters.popleft()
                self._take_locked(n)
                self._pending[future] = (loop, n)
                granted.append((loop, future, n))
            left = bool(self._waiters)
        for loop, future, n in granted:
            try:
                loop.call_soon_threadsafe(self._deliver, future, n)
            except RuntimeError:
                with self._lock:
                    owned = self._pending.pop(future, None) is not None  # a sweep may have taken it back already
                if owned:
                    self._give(n)  # that waiter's loop has closed; it will never resume
        if granted and left:
            self._on_grants_left_waiters()

    def _deliver(self, future: asyncio.Future[int], n: int) -> None:
        with self._lock:
            self._pending.pop(future, None)
        if future.done():
            self._give(n)
        else:
            future.set_result(n)


class Reservation:
    """Bytes of a ``ByteBudget``. Shrinks, splits and releases; never grows."""

    def __init__(self, budget: "ByteBudget", nbytes: int) -> None:
        self._budget = budget
        self._nbytes = nbytes
        self._live = True

    @property
    def nbytes(self) -> int:
        with self._budget._lock:
            return self._nbytes

    @property
    def released(self) -> bool:
        with self._budget._lock:
            return not self._live

    def resize_down(self, n: int) -> None:
        """Keep ``n`` bytes and give the rest back now (wakes waiters). The only resize: a reservation never grows."""
        with self._budget._lock:
            if not self._live:
                raise ValueError("the reservation is released")
            if n < 0 or n > self._nbytes:
                raise ValueError("a reservation can only shrink")
            freed = self._nbytes - n
            self._nbytes = n
        self._budget._give(freed)

    def split(self, n: int) -> "Reservation":
        """Take ``n`` of these bytes into a reservation of their own; the total held is unchanged."""
        with self._budget._lock:
            if not self._live:
                raise ValueError("the reservation is released")
            if n < 0 or n > self._nbytes:
                raise ValueError("cannot split off more than the reservation holds")
            self._nbytes -= n
            return Reservation(self._budget, n)

    def release(self) -> None:
        """Give every byte back. Safe to call again."""
        with self._budget._lock:
            if not self._live:
                return
            self._live = False
            freed, self._nbytes = self._nbytes, 0
        self._budget._give(freed)


class ReservationHold:
    """The explicit hand-over slot between the code that reserves and the code that pushes: ``put`` once, ``take`` once.

    A reservation still in the slot when ``release`` is called (the batch failed before anyone took it) is released.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reservation: Reservation | None = None
        self._put = False

    def put(self, reservation: Reservation) -> None:
        with self._lock:
            if self._put:
                raise ValueError("the hold already received a reservation")
            self._put = True
            self._reservation = reservation

    def take(self) -> Reservation | None:
        """The reservation, once; ``None`` when nothing was put or it was already taken."""
        with self._lock:
            out, self._reservation = self._reservation, None
            return out

    def release(self) -> None:
        held = self.take()
        if held is not None:
            held.release()


class ByteBudget(_ByteGate):
    """The bytes a process may hold in vector buffers (``vector_budget()``): process-wide, cross-loop, first come first served.

    ``reserve(n)`` waits for room. ``buffer_share`` (default all of ``capacity``) is what buffers may hold; a request
    above it is granted alone when nothing is held, so ``held <= buffer_share + one oversized grant``.
    """

    def __init__(self, capacity: int, buffer_share: int | None = None) -> None:
        share = capacity if buffer_share is None else buffer_share
        super().__init__(share)
        self._capacity = capacity
        self._listeners: list[Callable[[], None]] = []

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def held(self) -> int:
        with self._lock:
            return self._used

    async def reserve(self, n: int) -> Reservation:
        await self._acquire(n)
        return Reservation(self, n)

    def add_pressure_listener(self, fn: Callable[[], None]) -> Callable[[], None]:
        """Call ``fn`` (from whatever thread triggered it) when a reservation has to wait, and again when a grant leaves
        others waiting. Returns the function that removes it. ``fn`` must not block."""
        with self._lock:
            self._listeners.append(fn)

        def remove() -> None:
            with self._lock, contextlib.suppress(ValueError):
                self._listeners.remove(fn)

        return remove

    def _notify(self, *, isolate_cancel: bool = False) -> None:
        """Run every listener. A listener's ``CancelledError`` aborts the waiting caller that triggered it; after a grant
        (``isolate_cancel``) the caller is a releaser whose bytes are already back, so it is not let out of ``release()``."""
        with self._lock:
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn()
            except Exception as e:
                log_failure(logger, "byte_budget.listener_failed", e, level=logging.WARNING, include_error_text=False)
            except asyncio.CancelledError:
                if not isolate_cancel:
                    raise

    def _on_waiting(self) -> None:
        self._notify()

    def _on_grants_left_waiters(self) -> None:
        self._notify(isolate_cancel=True)


class WireSlots(_ByteGate):
    """A process-wide byte gate for the transient a store builds while it serialises one flush.

    ``take(n)`` waits first come first served; ``n`` above the limit is granted alone when nothing is in use. The bytes
    are separate from the ``ByteBudget``, so a flush never waits on buffer space.
    """

    @property
    def in_use(self) -> int:
        with self._lock:
            return self._used

    @asynccontextmanager
    async def take(self, n: int) -> AsyncGenerator[None, None]:
        await self._acquire(n)
        try:
            yield
        finally:
            self._give(n)
