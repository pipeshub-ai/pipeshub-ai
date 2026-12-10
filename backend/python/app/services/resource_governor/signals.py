"""Measurements about indexing that nothing acts on yet: how long a record takes to show up at the embedding window, how long
records wait for the cluster lease, and how the vector store is answering writes.

They are plain accumulators with one lock each. Reporting never blocks and never raises, readers never reset anything (so any
number of readers see the same figures), and none of them is read by the governor's control law: attaching a reader changes no
limit.

Process-wide default instances, for the same reason ``feedback.get_default_downstream_feedback`` has one: the places that observe
these things are far apart (the consumers, the embedding path, the vector writer).
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, TypeVar, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Callable

T_co = TypeVar("T_co", covariant=True)


@runtime_checkable
class SignalSource(Protocol[T_co]):
    """What a controller may know about one part of the indexing path, and the only way it may know it.

    Contract: ``snapshot()`` returns an immutable value (a frozen dataclass) describing the source now. It is read-only (it changes
    nothing, so any number of readers see the same figures and none can take what another is waiting for), cheap, safe from any thread
    or loop, and never raises or blocks on I/O. Counts that only grow are cumulative since the source was built, so a reader takes
    differences; levels (a queue length, a share) are as of the call. A source that has nothing to say yet says so in its value
    (``None`` fields), it does not guess.
    """

    def snapshot(self) -> T_co: ...


# -- record lead time ----------------------------------------------------------------------------------------------------

#: Samples the lead estimate looks at.
LEAD_WINDOW = 64
#: Landed records needed before the estimate is the samples' and not the prior.
LEAD_MIN_SAMPLES = 5
#: What a record is assumed to need between its admission and its first embedding until enough records have landed.
LEAD_PRIOR_S = 30.0
LEAD_QUANTILE = 0.9


@dataclass(frozen=True)
class LeadReading:
    """``seconds``: the estimate (the prior until ``samples`` reaches ``LEAD_MIN_SAMPLES``). ``total`` counts records since the start; ``recent`` holds the
    window's samples, oldest first (a reader that saw ``seen`` records takes the last ``total - seen`` of them)."""

    seconds: float
    samples: int
    total: int
    prior: bool
    recent: tuple[float, ...] = ()


class RecordLeadMeter:
    """Seconds from a record's admission to the index pool to the first embedding batch it sends: how long a raised limit takes to show."""

    def __init__(self, *, window: int = LEAD_WINDOW, prior_s: float = LEAD_PRIOR_S) -> None:
        self._lock = threading.Lock()
        self._samples: deque[float] = deque(maxlen=window)
        self._prior_s = prior_s
        self._total = 0

    def observe(self, seconds: float) -> None:
        if not (seconds >= 0.0) or math.isinf(seconds):
            return
        with self._lock:
            self._samples.append(seconds)
            self._total += 1

    def snapshot(self) -> LeadReading:
        with self._lock:
            recent = tuple(self._samples)
            total = self._total
        samples = sorted(recent)
        if len(samples) < LEAD_MIN_SAMPLES:
            return LeadReading(self._prior_s, len(samples), total, True, recent)
        index = min(len(samples) - 1, math.ceil(LEAD_QUANTILE * len(samples)) - 1)
        return LeadReading(samples[index], len(samples), total, False, recent)


# -- cluster lease wait --------------------------------------------------------------------------------------------------

#: Completed waits older than this are not part of a reading.
LEASE_WINDOW_S = 5.0
_LEASE_KEEP = 256


@dataclass(frozen=True)
class LeaseWaitReading:
    """What the records asked for a cluster lease went through.

    ``max_wait_s`` is the longest wait that ended in the window, ``oldest_waiting_s`` the age of the record that has been waiting
    longest *now* (it counts before that record's wait has ended, so a stuck lease shows at once), and ``wait_s`` the larger of the
    two. ``records_total`` and ``wait_total_s`` count every record that asked since the start (waits that ended).
    """

    max_wait_s: float
    oldest_waiting_s: float
    waiting: int
    records_in_window: int
    records_total: int
    wait_total_s: float

    @property
    def wait_s(self) -> float:
        return max(self.max_wait_s, self.oldest_waiting_s)


def is_index_lease_pool(pool: str | None) -> bool:
    """The lease pools the index tiers use; every pool whose name starts with ``parsing`` is a parsing pool and is not one of them."""
    return pool is not None and not pool.startswith("parsing")


class LeaseWaitMeter:
    """Per-record wait for a cluster lease, measured where a record starts and stops waiting at the lease phase."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._ended: deque[tuple[float, float, str | None]] = deque(maxlen=_LEASE_KEEP)  # (ended at, waited, pool)
        self._waiting: dict[int, tuple[float, str | None]] = {}
        self._next = 0
        self._records = 0
        self._wait_total = 0.0

    def entered(self, pool: str | None) -> int:
        """A record starts waiting for a lease; the token goes back to ``left``."""
        with self._lock:
            self._next += 1
            self._waiting[self._next] = (self._clock(), pool)
            return self._next

    def left(self, token: int) -> None:
        """The wait ended however it ended (granted, timed out, cancelled)."""
        with self._lock:
            entry = self._waiting.pop(token, None)
            if entry is None:
                return
            now = self._clock()
            waited = max(0.0, now - entry[0])
            self._ended.append((now, waited, entry[1]))
            self._records += 1
            self._wait_total += waited

    def immediate(self, pool: str | None) -> None:
        """A record was granted its lease without waiting."""
        with self._lock:
            self._ended.append((self._clock(), 0.0, pool))
            self._records += 1

    def snapshot(self) -> LeaseWaitReading:
        """The waits of the index pools over the last ``LEASE_WINDOW_S`` seconds."""
        return self.window(LEASE_WINDOW_S, index_only=True)

    def window(self, window_s: float, *, index_only: bool = True) -> LeaseWaitReading:
        """The same over ``window_s`` seconds; ``index_only=False`` includes the parsing pools too."""
        with self._lock:
            now = self._clock()
            ended = [(w, p) for at, w, p in self._ended if now - at <= window_s and (not index_only or is_index_lease_pool(p))]
            ages = [now - at for at, p in self._waiting.values() if not index_only or is_index_lease_pool(p)]
            records, total = self._records, self._wait_total
        return LeaseWaitReading(
            max_wait_s=max((w for w, _ in ended), default=0.0),
            oldest_waiting_s=max(ages, default=0.0),
            waiting=len(ages),
            records_in_window=len(ended),
            records_total=records,
            wait_total_s=total,
        )


# -- vector store writes -------------------------------------------------------------------------------------------------

#: Flushes kept for the baseline and for the recent figure.
WRITE_KEEP = 256
WRITE_RECENT = 16
WRITE_MIN_BASELINE = 32
WRITE_BASELINE_QUANTILE = 0.1


@dataclass(frozen=True)
class VectorWriteReading:
    """``ratio``: the recent seconds per point the store took (from sending the request to its answer) over the usual (baseline)
    seconds per point, None until there are enough flushes. ``queue_wait_s``: the recent median seconds a flush waited in this process
    (for a writer slot, the wire gate, the precision checks) before its request was sent; None until a flush was timed. It is the
    process's own queueing, apart from the store's speed. The three counts are cumulative."""

    ratio: float | None
    flushes_total: int
    points_total: int
    errors_total: int
    queue_wait_s: float | None = None


class VectorWriteStats:
    """How the vector store answers the writer: per flush, the seconds it took per point, whether it failed, and apart from both how
    long the flush queued here before its request was sent."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._per_point: deque[float] = deque(maxlen=WRITE_KEEP)
        self._queued: deque[float] = deque(maxlen=WRITE_KEEP)
        self._flushes = 0
        self._points = 0
        self._errors = 0

    def note_flush(self, points: int, seconds: float, *, ok: bool, queued_s: float = 0.0) -> None:
        """One flush of ``points`` points: the store took ``seconds`` from the request being sent to its answer, after the flush queued
        ``queued_s`` here. A failed flush counts as an error only; its time says nothing about the store."""
        with self._lock:
            self._flushes += 1
            if queued_s >= 0.0 and not math.isinf(queued_s):
                self._queued.append(queued_s)
            if not ok:
                self._errors += 1
                return
            self._points += max(0, points)
            if points > 0 and seconds >= 0.0 and not math.isinf(seconds):
                self._per_point.append(seconds / points)

    def snapshot(self) -> VectorWriteReading:
        with self._lock:
            samples = list(self._per_point)
            queued = sorted(list(self._queued)[-WRITE_RECENT:])
            counts = (self._flushes, self._points, self._errors)
        ratio: float | None = None
        if len(samples) >= WRITE_MIN_BASELINE:
            baseline = sorted(samples)[int(WRITE_BASELINE_QUANTILE * (len(samples) - 1))]
            recent = sorted(samples[-WRITE_RECENT:])[min(WRITE_RECENT, len(samples)) // 2]
            if baseline > 0.0:
                ratio = recent / baseline
        return VectorWriteReading(ratio, *counts, queue_wait_s=queued[len(queued) // 2] if queued else None)


# -- process-wide defaults -----------------------------------------------------------------------------------------------
# The places that observe these things are far apart (the embedding path, the vector writer), so each has one shared instance, as
# ``feedback.get_default_downstream_feedback`` does. A caller or a test that wants its own passes it to ``set_default_*``.


class _Defaults:
    lock = threading.Lock()
    lead: RecordLeadMeter | None = None
    writes: VectorWriteStats | None = None


def get_default_lead_meter() -> RecordLeadMeter:
    with _Defaults.lock:
        if _Defaults.lead is None:
            _Defaults.lead = RecordLeadMeter()
        return _Defaults.lead


def set_default_lead_meter(meter: RecordLeadMeter | None) -> None:
    """Replace the shared meter; ``None`` goes back to creating one on first use."""
    with _Defaults.lock:
        _Defaults.lead = meter


def get_default_vector_write_stats() -> VectorWriteStats:
    with _Defaults.lock:
        if _Defaults.writes is None:
            _Defaults.writes = VectorWriteStats()
        return _Defaults.writes


def set_default_vector_write_stats(stats: VectorWriteStats | None) -> None:
    with _Defaults.lock:
        _Defaults.writes = stats
