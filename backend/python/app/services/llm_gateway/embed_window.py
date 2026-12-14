"""How many embedding batches one process keeps in flight for a provider key that has a rate limit.

``W = clamp(ceil(1.5 * a * L), 1, cap_eff)``, recomputed once a second, where ``a`` is this process's own admission rate
(a 30 s average) and ``L`` the average time a batch holds its slot after it was admitted (send start to slot release,
the vector write included). ``W`` grows by half per recompute only while the process is the bottleneck: a batch was admitted,
every slot was in use at some instant and the median admission wait was under a second. Otherwise ``W`` is the formula, so
an idle process decays to one slot. ``cap_eff`` keeps the slots inside the byte budget: every slot in flight holds its
reservation.

``a`` and ``L`` are this process's own, there is no share of the fleet in it: a loaded process among idle ones grows until
the shared bucket, not the window, is what holds it back.

The window is also sized from the limit (Little's law): the rate the key allows, in batches of the size this process sends, times
how long a batch holds its slot. A process that is the bottleneck (it admits at once and uses every slot) goes straight to that
size instead of climbing by half each second, and a window that is only waiting for the bucket never drops below what the
current rate needs: the 30 s average of the admission rate lags a ramp and would hold the window at half of what the limit allows.

A record's batches take a slot of the record's own gate (``per_record = W``) and then one of the process-wide ``W``, in arrival order.
"""

from __future__ import annotations

import contextlib
import logging
import math
import threading
import time
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.services.llm_gateway.limiter import CrossLoopSemaphore
from app.utils.env_utils import env_int

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

#: The most batches one process keeps in flight per key, whatever the rate and memory allow. A provider that answers in 4 s and
#: is sent ~700-token batches needs about 75 of them in flight to use 1M tokens a minute.
MAX_INFLIGHT = env_int("EMBEDDING_INFLIGHT_PER_PROCESS", 128, lo=1)  # a value that is not a number keeps the default
RECOMPUTE_EVERY_S = 1.0
RATE_TIME_CONSTANT_S = 30.0
HOLD_ALPHA = 0.2
RESERVED_ALPHA = 0.2
GROWTH = 1.5
WAIT_P50_BINDING_S = 1.0
#: The share of a configured limit the bucket aims at, and how far above the Little size the window may be sized.
TARGET_SHARE = 0.85
LITTLE_MARGIN = 1.2
#: Intervals with no work before an idle window decays to its formula.
IDLE_INTERVALS_BEFORE_DECAY = 5
#: Share of the byte budget the slots may hold (buffers get three quarters, the wire gate the rest).
BUFFER_FRACTION = 0.75
_MAX_WAIT_SAMPLES = 512

logger = logging.getLogger(__name__)

#: A process using less than this share of its key's limit, with its slots idle and no queue at the bucket, is supply-bound.
SUPPLY_BOUND_BELOW = 0.5
#: One log line per key and this many seconds while it stays supply-bound.
SUPPLY_LOG_EVERY_S = 300.0
#: The shares are averaged over this long, and judged only after the process has been busy that long.
SUPPLY_TIME_CONSTANT_S = 10.0
SUPPLY_WARM_UP_S = 20.0

#: Process counters and gauges (``embed_rate_*``), read by an exporter and by the tests.
GAUGES: dict[str, float] = {}


#: A bucket admission that took less than this is read as granted without a wait (the store's own round trip is not a wait).
ZERO_WAIT_S = 0.05


@dataclass(frozen=True)
class Headroom:
    """What one key's window has seen, as numbers nothing resets.

    ``share``: this process's admitted rate as a share of what the key's limit lets it send, the larger of the token share and the
    request share; None when the key has no limit or nothing was admitted yet. The ``*_wait_s`` and ``*_waits`` fields, ``admissions``
    and ``zero_wait_admissions`` are cumulative since the window was built, so two readers see the same totals and a reader takes
    differences. ``waiting_batches`` is how many batches are at the bucket right now. ``wait_s`` is the three waits added: the slot of
    the window, the byte budget and the bucket (a reader that wants only one of them has it separately).
    """

    share: float | None
    tpm_share: float | None
    rpm_share: float | None
    slot_wait_s: float
    slot_waits: int
    byte_wait_s: float
    byte_waits: int
    bucket_wait_s: float
    bucket_waits: int
    waiting_batches: int
    admissions: int
    zero_wait_admissions: int
    window: int
    in_use: int
    capped: bool = False  # the window is at the most slots the byte budget and the in-flight cap allow: the window itself holds the key down

    @property
    def wait_s(self) -> float:
        return self.slot_wait_s + self.byte_wait_s + self.bucket_wait_s


class BucketWait:
    """One batch's stay in the key's queue (``EmbedWindow.bucket_wait``). ``seconds``, set when it leaves, is the time spent at the
    bucket, without the time spent waiting for bytes again."""

    def __init__(self, window: EmbedWindow) -> None:
        self._window = window
        self.away_s = 0.0
        self.seconds = 0.0

    async def bytes_again(self, take: Callable[[], Awaitable[None]]) -> None:
        """Run ``take``, the batch's byte reservation made again after a pause released it, as a byte wait: the batch is not at the
        bucket meanwhile."""
        window = self._window
        started = window.clock()
        with window._lock:
            window._waiting_batches -= 1
        try:
            await take()
        finally:
            waited = max(0.0, window.clock() - started)
            self.away_s += waited
            with window._lock:
                window._waiting_batches += 1
                window._byte_wait_s += waited
                window._byte_waits += 1


class RecordGate:
    """One record's concurrency: a semaphore whose limit follows ``per_record``."""

    def __init__(self, window: EmbedWindow, limit: int, fixed: int | None = None) -> None:
        self.window = window
        self.fixed = fixed  # the operator's per-record count, when set: it replaces ``per_record``, the process window still applies
        self.sem = CrossLoopSemaphore(fixed or limit)

    @property
    def limit(self) -> int:
        return self.sem.limit


class Slot:
    """A batch's place in the window, from before its admission until its write is done."""

    def __init__(self, window: EmbedWindow) -> None:
        self._window = window
        self._admitted_at: float | None = None
        self.released = False

    def admitted(self) -> None:
        """The batch was admitted and is about to send: ``L`` counts from here."""
        if self._admitted_at is None:
            self._admitted_at = self._window.clock()


class EmbedWindow:
    """The window of one provider key in one process."""

    def __init__(
        self, *, clock: Callable[[], float] = time.monotonic, capacity: Callable[[], int] | None = None,
        max_inflight: int = MAX_INFLIGHT, limits: Callable[[], Any] | None = None,
    ) -> None:  # fmt: skip
        self.clock = clock
        self._limits = limits
        self._capacity = capacity
        self._max = max_inflight
        self._lock = threading.RLock()
        self._records: weakref.WeakSet[RecordGate] = weakref.WeakSet()
        self._sem = CrossLoopSemaphore(1)
        self._w = 1
        self._in_use = 0
        self._last = clock()
        self._admits = 0
        self._saturated = False
        self._waits: list[float] = []
        self._rate = 0.0  # admissions per second, averaged over about 30 s
        self._hold = 0.0  # seconds a batch holds its slot after admission
        self._reserved = 0.0  # bytes a batch reserves
        self._batch_requests = 0.0  # requests and tokens an admitted batch costs, averaged
        self._batch_tokens = 0.0
        self._cap_bytes = max_inflight
        self._admit_tokens = 0.0  # tokens admitted in this interval
        self._admit_requests = 0.0  # requests admitted in this interval
        self._req_rate = 0.0  # requests a second this process admits, averaged
        self._occupied = 0.0  # slot-seconds in use so far in this interval
        self._occupied_at = clock()
        self._busy_s = 0.0  # seconds the process has been busy without a break
        self._active_at = clock()  # the last moment work was seen: a slot taken or handed back, a batch admitted
        self._active_since = clock()  # when the current stretch of work began (after an interval with none seen)
        self._tok_rate = 0.0  # tokens a second this process admits, averaged
        self._util = 0.0  # share of the window's slots in use, averaged
        self.supply_bound = False
        self.supply_bound_total = 0
        self._live = 1  # processes of the fleet that admitted lately (their rate is read as this process's, times this)
        self._live_asked_at = float("-inf")
        self._supply_logged_at = float("-inf")
        self._idle = 0  # consecutive intervals with nothing admitted and nothing in flight
        self.hand_backs_at_cap = 0
        # Read-only accumulators for ``headroom()``: nothing here is cleared and nothing in the window's own rules reads it.
        self._slot_wait_s = 0.0
        self._slot_waits = 0
        self._byte_wait_s = 0.0
        self._byte_waits = 0
        self._bucket_wait_s = 0.0
        self._bucket_waits = 0
        self._waiting_batches = 0
        self._admissions_total = 0
        self._zero_wait_total = 0

    # -- the numbers --

    @property
    def window(self) -> int:
        """``W``: batches this process keeps in flight."""
        with self._lock:
            return self._w

    @property
    def cap_eff(self) -> int:
        """The most slots the byte budget and ``EMBEDDING_INFLIGHT_PER_PROCESS`` allow; never below 1."""
        with self._lock:
            return self._cap_locked()

    def _cap_locked(self) -> int:
        capacity = self._capacity() if self._capacity is not None else 0
        if capacity <= 0 or self._reserved <= 0:
            self._cap_bytes = self._max
        else:
            self._cap_bytes = max(1, int(BUFFER_FRACTION * capacity / self._reserved))
        return max(1, min(self._max, self._cap_bytes))

    @property
    def bound_by(self) -> str:
        """What holds the key below its limit: ``records`` (too few batches in the process: raise the records indexed at once or add
        workers), ``bytes`` (raise ``EMBEDDING_VECTOR_BUFFER_BYTES``), ``window`` (the cap) or ``rate`` (the bucket)."""
        with self._lock:
            if self.supply_bound:
                return "records"
            cap = self._cap_locked()
            if self._w >= cap:
                return "bytes" if self._cap_bytes < self._max else "window"
            return "rate"

    def snapshot(self) -> Headroom:
        """``SignalSource`` view of the key for a controller that watches it (see ``Headroom``). It takes the window's lock for a copy and changes nothing."""
        with self._lock:
            tpm_share, rpm_share = self._shares_locked()
            shares = [x for x in (tpm_share, rpm_share) if x is not None]
            return Headroom(
                share=max(shares) if shares else None, tpm_share=tpm_share, rpm_share=rpm_share,
                slot_wait_s=self._slot_wait_s, slot_waits=self._slot_waits,
                byte_wait_s=self._byte_wait_s, byte_waits=self._byte_waits,
                bucket_wait_s=self._bucket_wait_s, bucket_waits=self._bucket_waits,
                waiting_batches=self._waiting_batches, admissions=self._admissions_total,
                zero_wait_admissions=self._zero_wait_total, window=self._w, in_use=self._in_use,
                capped=self._w >= self._cap_locked(),
            )

    @contextlib.contextmanager
    def bucket_wait(self) -> Iterator[BucketWait]:
        """Around a batch's wait in the key's queue: it counts as waiting there, and the time it spent there is added up when it leaves.
        Time the batch spends taking its bytes back during a provider's pause (``BucketWait.bytes_again``) is a byte wait, not a bucket one."""
        waiting = BucketWait(self)
        started = self.clock()
        with self._lock:
            self._waiting_batches += 1
        try:
            yield waiting
        finally:
            waiting.seconds = max(0.0, self.clock() - started - waiting.away_s)
            with self._lock:
                self._waiting_batches -= 1
                self._bucket_wait_s += waiting.seconds
                self._bucket_waits += 1

    def note_byte_wait(self, seconds: float) -> None:
        """A batch waited ``seconds`` for the byte budget before it could ask for an admission."""
        with self._lock:
            self._byte_wait_s += max(0.0, seconds)
            self._byte_waits += 1

    @property
    def in_use(self) -> int:
        with self._lock:
            return self._in_use

    # -- records --

    @contextlib.contextmanager
    def record(self, fixed: int | None = None) -> Iterator[RecordGate]:
        """A record's gate for the length of its embedding; ``fixed`` is a per-record count that replaces the window's."""
        with self._lock:
            gate = RecordGate(self, 1, fixed)
            self._records.add(gate)
            self._apply_locked()
        try:
            yield gate
        finally:
            with self._lock:
                self._records.discard(gate)
                self._apply_locked()

    def active_records(self) -> int:
        with self._lock:
            return len(self._records)

    def per_record(self) -> int:
        with self._lock:
            return self._per_record_locked()

    def _per_record_locked(self) -> int:
        # A record may use every slot of the process: slots are handed out in arrival order, so a record whose batches run out
        # (its tail) does not strand the slots another record could use. The process-wide ``W`` is what bounds the total.
        return max(1, self._w)

    def _apply_locked(self) -> None:
        self._sem.set_limit(self._w)
        per = self._per_record_locked()
        for gate in list(self._records):
            gate.sem.set_limit(gate.fixed or per)
        GAUGES["embed_rate_window"] = self._w
        GAUGES["embed_rate_inflight_cap"] = self._cap_locked()
        for by in ("rate", "window", "bytes"):
            GAUGES[f"embed_rate_bound.{by}"] = 0.0
        cap = self._cap_locked()
        GAUGES[f"embed_rate_bound.{'rate' if self._w < cap else ('bytes' if self._cap_bytes < self._max else 'window')}"] = 1.0

    # -- slots --

    @contextlib.asynccontextmanager
    async def slot(self, gate: RecordGate):  # noqa: ANN201 - an async context manager of a Slot
        """Take the record's place, then the process's, for one batch; hand both back when it is done."""
        self._tick()
        asked = self.clock()
        await gate.sem.acquire()
        try:
            await self._sem.acquire()
        except BaseException:
            gate.sem.release()
            raise
        slot = Slot(self)
        with self._lock:
            self._account_occupancy_locked()
            self._note_active_locked()
            self._slot_wait_s += max(0.0, self.clock() - asked)
            self._slot_waits += 1
            self._in_use += 1
            if self._in_use >= self._w:
                self._saturated = True
        try:
            yield slot
        finally:
            with self._lock:
                self._account_occupancy_locked()
                self._active_at = self.clock()
                self._in_use -= 1
                if slot._admitted_at is not None:
                    held = max(0.0, self.clock() - slot._admitted_at)
                    self._hold = held if self._hold <= 0 else (1 - HOLD_ALPHA) * self._hold + HOLD_ALPHA * held
                slot.released = True
            self._sem.release()
            gate.sem.release()
            self._tick()

    def note_admitted(self, wait_s: float, cost: Any = None, *, bucket_wait_s: float | None = None) -> None:  # noqa: ANN401 - a rate_bucket.Cost
        """A batch of this process was admitted after waiting ``wait_s`` (byte budget and bucket together) for the bucket; ``cost`` is what it
        was charged. ``bucket_wait_s``: the part of it spent in the bucket's queue, when the caller measured it; it alone decides whether the
        admission counts as granted without a wait (``wait_s`` when not given)."""
        with self._lock:
            self._admits += 1
            self._note_active_locked()
            self._admissions_total += 1
            if (wait_s if bucket_wait_s is None else bucket_wait_s) < ZERO_WAIT_S:
                self._zero_wait_total += 1
            if cost is not None:
                self._admit_requests += float(max(1, cost.requests))
                self._admit_tokens += float(max(0, cost.tokens))
                n = float(max(1, cost.requests))
                t = float(max(0, cost.tokens))
                self._batch_requests = n if self._batch_requests <= 0 else 0.9 * self._batch_requests + 0.1 * n
                self._batch_tokens = t if self._batch_tokens <= 0 else 0.9 * self._batch_tokens + 0.1 * t
            if len(self._waits) < _MAX_WAIT_SAMPLES:
                # The binding test reads the bucket's own wait: a wait for local buffer bytes says nothing about the provider's rate.
                self._waits.append(max(0.0, wait_s if bucket_wait_s is None else bucket_wait_s))

    def _note_active_locked(self) -> None:
        """Work is seen now. With nothing in flight and nothing seen since the last recompute, a new stretch of work starts here:
        the time before it was idle, however long the window went without a tick."""
        now = self.clock()
        if self._in_use == 0 and self._active_at <= self._last:
            self._active_since = now
        self._active_at = now

    def note_reserved(self, nbytes: int) -> None:
        """A batch reserved ``nbytes`` (``batch_bytes + extra_bytes``): the cap follows the average."""
        with self._lock:
            n = float(max(1, nbytes))
            self._reserved = n if self._reserved <= 0 else (1 - RESERVED_ALPHA) * self._reserved + RESERVED_ALPHA * n
            self._w = min(self._w, self._cap_locked())  # a lower byte cap holds for the next grant; slots already held drain
            self._apply_locked()

    # -- recompute --

    def _account_occupancy_locked(self) -> None:
        """Add the slot-seconds since the last change: ``_in_use`` is integrated over time, so the share of slots in use does not
        depend on whether a completion or the next acquisition is seen first."""
        now = self.clock()
        self._occupied += self._in_use * max(0.0, now - self._occupied_at)
        self._occupied_at = now

    def _tick(self) -> None:
        with self._lock:
            now = self.clock()
            if now - self._last >= RECOMPUTE_EVERY_S:
                self._recompute_locked(now)

    def tick(self) -> None:
        """Recompute now if a second has passed (tests and the admission path call it; slots call it themselves)."""
        self._tick()

    def _share_locked(self, rate: float, per_minute: int | None) -> float | None:
        """The one formula for a share: this process's admitted ``rate`` (a second) over what ``per_minute`` allows it at the target
        share, times the processes of the fleet. None when there is no such limit or nothing was admitted yet (no rate to read)."""
        if not per_minute or self._admissions_total == 0:
            return None
        return self._live * rate / (TARGET_SHARE * per_minute / 60.0)

    def _shares_locked(self) -> tuple[float | None, float | None]:
        """``(token share, request share)`` of the key's limit; each None when that limit is not set."""
        limits = self._limits() if self._limits is not None else None
        if limits is None:
            return None, None
        return self._share_locked(self._tok_rate, limits.tpm), self._share_locked(self._req_rate, limits.rpm)

    def _share_of_limit_locked(self) -> float | None:
        """This process's admitted rate as a share of what the key's limit allows it to send (the larger of the token and the request
        share), None when unknown."""
        shares = [share for share in self._shares_locked() if share is not None]
        return max(shares) if shares else None

    def _note_supply_locked(self, now: float, p50: float) -> None:
        """Say when the process, not the window or the bucket, is what holds the key below its limit: slots idle, no queue at
        the bucket, and less than ``SUPPLY_BOUND_BELOW`` of the limit used. It is the number of records in the process that holds it down."""
        share = self._share_of_limit_locked()
        busy = (self._tok_rate > 0 or self._req_rate > 0) and self._idle < IDLE_INTERVALS_BEFORE_DECAY and self._busy_s >= SUPPLY_WARM_UP_S
        self.supply_bound = bool(
            busy and share is not None and share < SUPPLY_BOUND_BELOW and p50 < WAIT_P50_BINDING_S and self._util < 0.9
        )
        GAUGES["embed_rate_limit_used_share"] = share if share is not None else 0.0
        GAUGES["embed_rate_bound.records"] = 1.0 if self.supply_bound else 0.0
        if self.supply_bound and now - self._supply_logged_at >= SUPPLY_LOG_EVERY_S:
            self._supply_logged_at = now
            self.supply_bound_total += 1
            GAUGES["embed_rate_supply_bound_total"] = GAUGES.get("embed_rate_supply_bound_total", 0.0) + 1
            logger.warning(
                "embed_rate.bound_by_records",
                extra={"bound_by": "records", "limit_used_pct": round(100 * (share or 0.0)), "window": self._w, "in_flight_pct": round(100 * self._util)},
            )

    def used_share(self) -> float | None:
        with self._lock:
            return self._share_of_limit_locked()

    def live_due(self, interval_s: float = 30.0) -> bool:
        """Whether it is time to ask the bucket how many processes of the fleet are admitting (and the ask is then made once)."""
        with self._lock:
            now = self.clock()
            if now - self._live_asked_at < interval_s:
                return False
            self._live_asked_at = now
            return True

    def note_live(self, live: int) -> None:
        """Processes that admitted in the last seconds, from the bucket: the share of the limit is this process's rate times it."""
        with self._lock:
            self._live = max(1, int(live))

    def _little_locked(self) -> int:
        """Slots the limit needs at this process's batch size and hold time (Little's law, with 20% over), 0 while unknown."""
        limits = self._limits() if self._limits is not None else None
        if limits is None or self._hold <= 0 or self._batch_requests <= 0:
            return 0
        rates = []
        if limits.rpm:
            rates.append(TARGET_SHARE * limits.rpm / 60.0 / self._batch_requests)
        if limits.tpm and self._batch_tokens > 0:
            rates.append(TARGET_SHARE * limits.tpm / 60.0 / self._batch_tokens)
        return math.ceil(LITTLE_MARGIN * min(rates) * self._hold) if rates else 0

    def _recompute_locked(self, now: float) -> None:
        dt = max(1e-6, now - self._last)
        self._last = now
        inst = self._admits / dt
        alpha = 1.0 - math.exp(-dt / RATE_TIME_CONSTANT_S)
        self._rate += alpha * (inst - self._rate)
        waits = sorted(self._waits)
        p50 = waits[len(waits) // 2] if waits else 0.0
        binding = self._admits >= 1 and (self._saturated or self._in_use >= self._w) and p50 < WAIT_P50_BINDING_S
        quick = 1.0 - math.exp(-dt / SUPPLY_TIME_CONSTANT_S)
        self._account_occupancy_locked()
        self._tok_rate += quick * (self._admit_tokens / dt - self._tok_rate)
        self._req_rate += quick * (self._admit_requests / dt - self._req_rate)
        self._util += quick * (min(1.0, self._occupied / (dt * max(1, self._w))) - self._util)
        if self._admits >= 1 or self._in_use > 0:
            # Only the time work was seen counts: a slot still held is busy up to now, otherwise up to the last activity, so an
            # idle stretch after the last batch (nothing ticked meanwhile) is not added as continuous activity.
            seen_until = now if self._in_use > 0 else min(now, self._active_at)
            self._busy_s += min(dt, max(0.0, seen_until - max(now - dt, self._active_since)))
        else:
            self._busy_s = 0.0
        self._note_supply_locked(now, p50)
        loaded = self._admits >= 1 and (self._saturated or self._in_use >= self._w)
        # The 30 s average lags a ramp; while the process is loaded its own rate over the last second is the better estimate.
        rate = max(self._rate, inst) if loaded else self._rate
        formula = math.ceil(GROWTH * rate * self._hold)
        target = formula
        busy = self._admits >= 1 or self._in_use > 0
        self._idle = 0 if busy else self._idle + 1
        if binding:
            target = max(formula, math.ceil(GROWTH * self._w), self._little_locked())
        elif self._idle < IDLE_INTERVALS_BEFORE_DECAY:
            # Batches take seconds, so most one-second intervals admit nothing even when every slot is busy. A window that has
            # been the bottleneck keeps what it has (up to what the limit can use) until the process has been idle for a while.
            target = max(formula, min(self._w, self._little_locked()))
        self._w = max(1, min(self._cap_locked(), target))
        self._admits = 0
        self._admit_tokens = 0.0
        self._admit_requests = 0.0
        self._occupied = 0.0
        self._saturated = self._in_use >= self._w
        self._waits = []
        self._apply_locked()


_WINDOWS: dict[str, EmbedWindow] = {}
_WINDOWS_LOCK = threading.Lock()


def window_for(key: object, limits: Callable[[], Any] | None = None) -> EmbedWindow:
    """The process's window for a provider key (a ``BucketKey``), built on first use."""
    pk = str(getattr(key, "pk", key))
    with _WINDOWS_LOCK:
        window = _WINDOWS.get(pk)
        if window is None:

            def capacity() -> int:
                from app.modules.transformers.vector_budget import vector_budget

                return vector_budget().capacity

            window = _WINDOWS[pk] = EmbedWindow(capacity=capacity, limits=limits)
        return window


@dataclass(frozen=True)
class KeyReading:
    """One provider key of this process: its headroom and how many records are embedding against it now."""

    key: str
    headroom: Headroom
    records: int
    limited: bool


@dataclass(frozen=True)
class KeysReading:
    keys: tuple[KeyReading, ...]


class ProcessKeys:
    """``SignalSource`` over every provider key this process has embedded with: ``limited`` says whether the key has a rate limit."""

    def snapshot(self) -> KeysReading:
        with _WINDOWS_LOCK:
            windows = sorted(_WINDOWS.items())
        return KeysReading(tuple(
            KeyReading(pk, w.snapshot(), w.active_records(), w._limits is not None and w._limits() is not None) for pk, w in windows
        ))


def reset_windows_for_tests() -> None:
    with _WINDOWS_LOCK:
        _WINDOWS.clear()
        GAUGES.clear()


def metrics_snapshot() -> dict[str, Any] | None:
    """What the operator's exporter serves about the embedding rate limit: the highest share of a limit this process uses, which
    of the four things holds a limited key down (the key with the most to say wins), and how often it said too few records."""
    with _WINDOWS_LOCK:
        windows = list(_WINDOWS.values())
    limited = [w for w in windows if w._limits is not None and w._limits() is not None]
    if not limited:
        return None
    for w in limited:
        w.tick()  # nothing may have ticked the window since its work stopped: the rates and the supply verdict decay here
    shares = [w.used_share() for w in limited]
    order = {"records": 3, "bytes": 2, "window": 1, "rate": 0}
    by = max((w.bound_by for w in limited), key=order.__getitem__)
    return {
        "used_share": max((x for x in shares if x is not None), default=0.0), "bound_by": by,
        "supply_bound_total": float(sum(w.supply_bound_total for w in windows)),  # a lifetime count: a limit removed from a key keeps it
    }
