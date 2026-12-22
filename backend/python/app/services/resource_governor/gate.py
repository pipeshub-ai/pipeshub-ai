"""Per-event-loop admission gate with weighted permits and interval-based
demand accounting.

See plan section 1.2 for why this cannot be a plain ``asyncio.Semaphore``
owned by a cross-thread controller, and section 4.1 for why demand is
accumulated continuously instead of point-sampled.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.services.resource_governor.committed_memory import (
    CommittedMemory,
    NoCommittedMemory,
)
from app.services.resource_governor.models import Pool, PoolDemand

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from app.services.resource_governor.registry import LimitRegistry

# Safety net between wakeups triggered by release()/limit changes — if a
# wakeup is ever missed, a waiter re-checks admission at worst this often
# instead of stalling indefinitely.
_SAFETY_NET_INTERVAL_SECONDS = 1.0
_UNSPACED_POLL_SECONDS = 0.05
# Reported permit hold times are kept per sample interval for the last this
# many intervals (PoolDemand.hold_seconds_by_sample), so the policy can widen
# its view past a sample that released only one or two permits.
_HOLD_SAMPLES_KEPT = 4
# Bound on one interval's hold times; past it the oldest of that interval go.
_MAX_HOLDS_PER_SAMPLE = 1024


@dataclass(frozen=True, slots=True)
class Permit:
    """One granted admission: who it is (``id``, unique within its gate), when it was granted, and whether it is one of the gate's
    warm-start permits (the first ``warm_start`` it ever granted).

    The one identity of an admitted record. ``land()`` says its memory has landed (the record sent its first embedding batch); the
    gate then stops counting it among the warm-start permits that have not landed. Releasing the permit without landing it ends the
    count just as well, so a record that fails or is cancelled first leaves nothing behind. Both are idempotent and safe from any thread.
    """

    id: int
    admitted_at: float
    warm: bool
    _gate: AdmissionGate = field(repr=False, compare=False)

    def land(self) -> None:
        self._gate.landed(self)


@dataclass(frozen=True)
class GateLoad:
    """What a gate has carried since it was built (``AdmissionGate.snapshot``): cumulative, so a reader takes differences.

    ``blocked_acquires`` counts acquires that had to wait, ``completions`` the permits returned, ``warm_unlanded`` the warm-start permits still out whose record has not landed; ``permit_seconds`` is the permits held, integrated over time (divide a
    difference by the limit and the seconds between two readings for the mean utilisation). ``in_use`` and ``waiting`` are as of the call.
    """

    at: float
    in_use: int
    waiting: int
    blocked_acquires: int
    permit_seconds: float
    completions: int = 0
    warm_unlanded: int = 0


class StartRateLimiter:
    """Token bucket spacing *admissions* (not releases) so newly granted
    work can't all start allocating memory at once (plan section 4,
    "Start-rate limiter"). One token refills every ``interval`` seconds, up
    to ``capacity`` banked tokens.
    """

    def __init__(
        self,
        interval: float,
        capacity: int,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._interval = interval
        self._capacity = float(capacity)
        self._clock = clock
        self._tokens = float(capacity)
        self._last_refill = clock()

    def try_consume(self) -> bool:
        now = self._clock()
        elapsed = now - self._last_refill
        if elapsed > 0:
            self._tokens = min(self._capacity, self._tokens + elapsed / self._interval)
            self._last_refill = now
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return True
        return False


class _Waiter:
    """One queued acquire. Woken by the gate; re-arms itself after each wake
    so a wake that did not lead to admission is not lost on the next one."""

    __slots__ = ("_loop", "_future")

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._future: asyncio.Future[None] = loop.create_future()

    def wake(self) -> None:
        if not self._future.done():
            self._future.set_result(None)

    async def wait(self, poll: float) -> None:
        # asyncio.wait, not wait_for: a poll timeout must not cancel the
        # future a later wake() will complete.
        await asyncio.wait({self._future}, timeout=poll)
        if self._future.done():
            self._future = self._loop.create_future()


class AdmissionGate:
    """Weighted admission control bound to the event loop that first uses it.

    Never revokes an in-flight permit: shrinking the limit only changes
    whether *future* acquires are admitted (plan principle 4). A gate used
    from a second, different event loop raises ``RuntimeError`` rather than
    silently corrupting its counters.
    """

    def __init__(
        self,
        pool: Pool,
        registry: LimitRegistry,
        *,
        rate_limiter: StartRateLimiter | None = None,
        clock: Callable[[], float] = time.monotonic,
        warm_start: int = 0,
        committed: CommittedMemory | None = None,
        floor: int = 0,
    ) -> None:
        self._pool = pool
        # Every admission reserves its expected memory here (see ``committed_memory``); the gate refuses a record the memory cannot
        # hold, but never below ``floor`` records in flight (the pool's pressure floor, which the policy keeps every pool at).
        self._committed: CommittedMemory = committed if committed is not None else NoCommittedMemory()
        self._floor = floor
        self._registry = registry
        self._rate_limiter = rate_limiter
        self._clock = clock

        self._loop: asyncio.AbstractEventLoop | None = None
        # Arrival-ordered waiters. Only the head is woken on a release or a
        # limit change, so a record's wait is bounded by its place in the
        # queue: with every waiter woken at once they all raced for the
        # permit, and one could lose that race for the whole of its
        # processing budget while newer arrivals went ahead of it.
        self._waiters: deque[_Waiter] = deque()
        self._unspaced: list[_Waiter] = []  # unspaced waiters in arrival order: the oldest passes a rate-blocked head first
        # Priority waiters sit at the front, in arrival order among themselves.
        self._priority_waiting = 0
        self._unsubscribe: Callable[[], None] | None = None

        self._in_use = 0
        self._permit_seconds = 0.0
        self._blocked_acquires = 0
        self._total_wait_seconds = 0.0
        self._completions = 0
        self._max_in_use = 0
        self._rate_limited_acquires = 0
        # Never reset (``drain_demand`` resets the interval figures above): what ``snapshot`` reports.
        self._blocked_total = 0
        self._admitted_total = 0
        self._completed_total = 0
        self._permit_seconds_total = 0.0
        # The first ``warm_start`` permits ever granted are warm; ``_warm_out`` holds those not yet landed or released.
        self._warm_start = warm_start
        self._warm_out: set[int] = set()
        self._reserved_out: set[int] = set()  # ids of the granted permits of a pool that reserves memory and not yet released: a second release of one is refused
        self._sample_holds: deque[float] = deque(maxlen=_MAX_HOLDS_PER_SAMPLE)
        self._holds_by_sample: deque[tuple[float, ...]] = deque(maxlen=_HOLD_SAMPLES_KEPT)
        self._last_change = clock()
        # Why the most recent refused acquire was refused, for observability only:
        # "none" (admitted, or nobody is waiting), "room" (in use plus cost exceeds the
        # limit), "memory" (committed memory would pass the line), "cap" (it exceeds the cap the caller passed) or "rate" (room was free
        # and the start-rate limiter denied it). Written on this gate's loop, read as a
        # single attribute.
        self._head_block = "none"

    # -- loop binding ---------------------------------------------------

    def _bind(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
            self._unsubscribe = self._registry.subscribe(self._pool, self._on_limit_changed)
        elif loop is not self._loop:
            raise RuntimeError(
                f"AdmissionGate for pool {self._pool.value!r} is bound to event "
                f"loop {self._loop!r} but was used from {loop!r}. One "
                "AdmissionGate instance must not be shared across event loops "
                "— obtain a separate gate for the other loop."
            )
        return loop

    def wake(self) -> None:
        """Re-check admission on this gate's loop. Safe from any thread."""
        loop = self._loop
        if loop is None:
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(self._wake_head)

    def _wake_head(self) -> None:
        if self._waiters:
            self._waiters[0].wake()

    def _on_limit_changed(self, _pool: Pool, _value: int) -> None:
        """Registry subscriber callback — may run on any thread."""
        self.wake()

    # -- bookkeeping -----------------------------------------------------

    def _fold_permit_seconds(self, now: float) -> None:
        elapsed = now - self._last_change
        if elapsed > 0:
            self._permit_seconds += self._in_use * elapsed
            self._permit_seconds_total += self._in_use * elapsed
        self._last_change = now

    def _passes_rate_blocked_head(self, spaced: bool) -> bool:  # noqa: FBT001
        """An unspaced acquire (light work, no start token) may pass a head whose only block is the start-rate limiter."""
        return not spaced and bool(self._waiters) and self._head_block == "rate"

    def _may_pass(self, waiter: _Waiter | None, spaced: bool) -> bool:  # noqa: FBT001
        """Passing a rate-blocked head is first come among the unspaced: a newer call queues behind an older one."""
        if not self._passes_rate_blocked_head(spaced):
            return False
        return (self._unspaced[0] is waiter) if self._unspaced else waiter is None

    def _try_admit(self, cost: int, cap: int | None = None, *, spaced: bool = True, as_head: bool = True) -> Permit | None:
        limit = self._registry.get(self._pool) if cap is None else cap
        # Deadlock guard: an oversized request (cost > limit, or limit fully
        # shrunk to 0) is still admitted alone rather than waiting forever.
        has_room = self._in_use == 0 or (self._in_use + cost <= limit)
        if not has_room:
            if as_head:
                self._head_block = "room" if cap is None else "cap"
            return None
        if self._in_use >= self._floor and not self._committed.admits(self._pool, self._clock()):
            if as_head:
                self._head_block = "memory"
            return None
        if spaced and self._rate_limiter is not None and not self._rate_limiter.try_consume():
            self._head_block = "rate"
            # Distinct from "no room": capacity was free, this acquire was
            # denied purely by the start-rate limiter. Tracked separately so
            # operators can tell "throttled by the burst smoother" apart
            # from "genuinely at the concurrency limit" (drain_demand/stats).
            self._rate_limited_acquires += 1
            return None
        now = self._clock()
        self._fold_permit_seconds(now)
        self._in_use += cost
        self._admitted_total += 1
        warm = self._admitted_total <= self._warm_start
        permit = Permit(self._admitted_total, now, warm, self)
        self._committed.reserve(self._pool, permit.id, now)
        if self._committed.reserves(self._pool):
            self._reserved_out.add(permit.id)
        if warm:
            self._warm_out.add(permit.id)
        self._max_in_use = max(self._max_in_use, self._in_use)
        if as_head:
            self._head_block = "none"
        return permit

    # -- public API ----------------------------------------------------

    async def acquire(
        self, cost: int = 1, timeout: float | None = None, *, cap: int | None = None, priority: bool = False,
        spaced: bool = True,
    ) -> Permit | None:
        """Acquire *cost* permits, against the pool's current limit or, when given, *cap*.

        *priority* puts the acquire ahead of every waiting normal acquire (behind earlier priority
        ones). It never exceeds the limit and takes nothing already granted: it only decides who is
        next when a permit frees. Callers bound how many priority acquires they have outstanding.

        *cap* is for work a process sharing this one's memory already admitted under its
        memory brake (``memory_domain.parse_admission_cap``): the pool's ceiling still
        bounds it, the brake does not apply twice.

        *spaced* False skips the start-rate limiter (and takes none of its tokens): the work is light, so
        spacing its start only adds latency (small CPU parses under ``PARSE_ADMISSION=classes``).

        Returns the ``Permit`` granted, or ``None`` on timeout rather than raising, so callers can
        respond with backpressure instead of an exception (plan section
        1.4 — a timeout here must never be treated as a service failure).
        """
        loop = self._bind()
        # Nobody may overtake a queued waiter, so a fresh arrival only takes
        # the fast path while the queue is empty. A priority acquire goes ahead of the
        # normal ones, so it may take free room even while they are queued, but not
        # ahead of an earlier priority waiter.
        if (not self._waiters or (priority and not self._priority_waiting)) and (permit := self._try_admit(cost, cap, spaced=spaced)):
            return permit
        if not priority and self._may_pass(None, spaced) and (permit := self._try_admit(cost, cap, spaced=False, as_head=False)):
            return permit

        wait_start = self._clock()
        self._blocked_acquires += 1
        self._blocked_total += 1
        deadline = None if timeout is None else wait_start + timeout
        waiter = _Waiter(loop)
        if priority:
            self._waiters.insert(self._priority_waiting, waiter)
            self._priority_waiting += 1
            # Wake the head, which may be this waiter, so it checks admission without waiting out the poll.
            self._wake_head()
        else:
            self._waiters.append(waiter)
        if not spaced:
            self._unspaced.append(waiter)
        try:
            while True:
                remaining = None if deadline is None else deadline - self._clock()
                if remaining is not None and remaining <= 0:
                    return None
                poll = (
                    _SAFETY_NET_INTERVAL_SECONDS
                    if remaining is None
                    else min(_SAFETY_NET_INTERVAL_SECONDS, remaining)
                )
                if not spaced and self._waiters[0] is not waiter:
                    poll = min(poll, _UNSPACED_POLL_SECONDS)  # nothing wakes it while a rate-blocked head holds the line
                await waiter.wait(poll)
                if deadline is not None and deadline - self._clock() <= 0:
                    return None  # a wake or poll that returns after the deadline must not grant a permit the caller has given up on
                if self._waiters[0] is waiter:
                    if permit := self._try_admit(cost, cap, spaced=spaced):
                        return permit
                elif self._may_pass(waiter, spaced) and (permit := self._try_admit(cost, cap, spaced=False, as_head=False)):
                    return permit
        finally:
            self._total_wait_seconds += self._clock() - wait_start
            with contextlib.suppress(ValueError):
                self._unspaced.remove(waiter)
            with contextlib.suppress(ValueError):
                self._waiters.remove(waiter)
                if priority:
                    self._priority_waiting -= 1
            if not self._waiters:
                self._head_block = "none"
            # Whether admitted or given up, the next in line gets its turn:
            # a limit that grew by several permits admits several waiters,
            # one wake at a time.
            self._wake_head()

    def release(self, cost: int = 1, held_seconds: float | None = None, *, permit: Permit | None = None) -> None:
        """Return *cost* permits. ``held_seconds``, when the holder knows it,
        is how long this permit was held; it feeds the pool's typical hold
        time (``PoolDemand.hold_seconds_by_sample``). ``permit`` is the one this acquire returned: releasing it ends its place among
        the warm-start permits whether or not its record landed."""
        if self._committed.reserves(self._pool) and (permit is None or permit._gate is not self or permit.id not in self._reserved_out):
            # An index record's reservation is keyed by its permit: a release without it (or with another gate's) would return a slot another
            # holder still uses (a permit already released too) and leave the reservation (and the memory the ledger counts for it) behind. Nothing changes: the caller's
            # retry with the right permit returns the slot once.
            msg = f"release of an index permit of pool {self._pool.value!r} without the permit it was granted"
            raise TypeError(msg)
        now = self._clock()
        self._fold_permit_seconds(now)
        released = min(cost, self._in_use)
        self._in_use -= released
        self._completions += 1
        self._completed_total += 1
        if permit is not None and permit._gate is self:  # ids are per gate: another gate's permit ends nothing here
            self._warm_out.discard(permit.id)
            self._reserved_out.discard(permit.id)
            self._committed.settle(self._pool, permit.id, now, released=True)
        if held_seconds is not None and held_seconds >= 0:
            self._sample_holds.append(held_seconds)
        self._wake_head()

    @contextlib.asynccontextmanager
    async def slot(self, cost: int = 1, timeout: float | None = None) -> AsyncIterator[bool]:
        """Context manager wrapping acquire/release.

        Yields whether the permit was granted — a caller that ignores a
        ``False`` yield and proceeds anyway is bypassing admission control,
        so this always yields the outcome rather than raising on timeout.
        """
        permit = await self.acquire(cost, timeout)
        try:
            yield permit is not None
        finally:
            if permit is not None:
                self.release(cost, permit=permit)

    def drain_demand(self) -> PoolDemand:
        """Read and reset the interval accumulators (plan section 4.1)."""
        now = self._clock()
        self._fold_permit_seconds(now)
        demand = PoolDemand(
            permit_seconds=self._permit_seconds,
            blocked_acquires=self._blocked_acquires,
            total_wait_seconds=self._total_wait_seconds,
            completions=self._completions,
            max_in_use=self._max_in_use,
            rate_limited_acquires=self._rate_limited_acquires,
            hold_seconds_by_sample=(*self._holds_by_sample, tuple(self._sample_holds)),
        )
        self._holds_by_sample.append(tuple(self._sample_holds))
        self._sample_holds.clear()
        self._permit_seconds = 0.0
        self._blocked_acquires = 0
        self._total_wait_seconds = 0.0
        self._completions = 0
        self._max_in_use = self._in_use
        self._rate_limited_acquires = 0
        return demand

    def landed(self, permit: Permit) -> None:
        """The record that holds *permit* has landed its memory; it no longer counts among the warm-start permits not landed."""
        self._warm_out.discard(permit.id)
        self._committed.settle(self._pool, permit.id, self._clock())

    def snapshot(self) -> GateLoad:
        """``SignalSource`` view of the gate: cumulative load and the current counts. Resets nothing, so it can be read as often as wanted."""
        now = self._clock()
        self._fold_permit_seconds(now)
        return GateLoad(now, self._in_use, len(self._waiters), self._blocked_total, self._permit_seconds_total,
                        self._completed_total, len(self._warm_out))

    @property
    def in_use(self) -> int:
        return self._in_use

    @property
    def limit(self) -> int:
        return self._registry.get(self._pool)

    @property
    def waiting(self) -> int:
        """Acquires queued on this gate right now."""
        return len(self._waiters)

    @property
    def head_block(self) -> str:
        """Why the last refused acquire was refused: ``none``, ``room``, ``cap`` or ``rate``."""
        return self._head_block

    def close(self) -> None:
        """Unsubscribe from the registry. Call on shutdown to avoid leaking
        a callback that bounces onto a closed event loop."""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
