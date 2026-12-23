"""The memory figures the record-concurrency tick sizes growth by, behind one small interface.

``MemoryReader`` is what ``RecordTick`` asks: once per policy sample it is shown what the sample saw (``observe``), and per index pool
it answers with ``MemoryFigures`` or ``None`` (``read``). ``None`` means "no figure": the pool is then deferred to the resource policy,
so a pool never grows blind.

``DeclaredMemoryReader`` is the default. It uses only what the governor already has: the cgroup's working set at the policy sample, the
memory the process uses when nothing is admitted (its idle reading), and how many records each index gate holds, charged at the
pool's declared size per record. The ratio of used to declared memory comes from ``memory_ratio.observed_ratio`` and the memory the
records admitted since the last sample may still allocate from the committed-memory ledger. A different ledger (one that
reserves memory per admitted record) can replace it by implementing the same two methods.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from app.services.resource_governor.committed_memory import (
    CommittedMemory,
    NoCommittedMemory,
)
from app.services.resource_governor.memory_ratio import (
    PRIOR_RATIO,
    RatioTracker,
    observed_ratio,
)
from app.services.resource_governor.models import Pool
from app.services.resource_governor.policy import (
    INDEX_HEAVY_WORKING_SET_GB,
    INDEX_LIGHT_WORKING_SET_GB,
    MEM_SOFT,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.services.resource_governor.models import ResourceSnapshot

_GIB = 1024**3
#: How much of an observed ratio above the prior is kept from one sample to the next (the ratio can fall back towards the prior).
RATIO_DECAY = 0.98
INDEX_POOLS = (Pool.INDEX_HEAVY, Pool.INDEX_LIGHT)


@dataclass(frozen=True, slots=True)
class MemorySample:
    """What one policy sample saw: the cgroup's reading, the permits every gate held (``{}`` before any gate exists), and how many workers share the cgroup."""

    snapshot: ResourceSnapshot
    in_use: Mapping[Pool, int]
    worker_count: int = 1


@dataclass(frozen=True, slots=True)
class MemoryFigures:
    """The memory view of one index pool.

    ``room``: records the memory still holds beyond what is admitted (negative: over-committed). ``dynamic_headroom_gb``: what is left of
    the soft limit now, this worker's share. ``declared_gb``: the pool's declared size per record. ``k_hat``: the learned used to
    declared ratio. ``k_obs``: the same ratio read over the records that have landed (never below the prior). ``idle_gb`` and
    ``used_gb``: the idle reading and the memory in use the room was computed from, for the log line of a limit change.
    """

    room: int
    dynamic_headroom_gb: float
    declared_gb: float
    k_hat: float
    k_obs: float
    idle_gb: float | None = None
    used_gb: float | None = None

    def describe(self) -> str:
        """The room and what it was computed from, in one word per figure."""
        known = "" if self.idle_gb is None or self.used_gb is None else f" idle={self.idle_gb:.2f}GiB used={self.used_gb:.2f}GiB"
        return f"room={self.room} per_record={max(self.k_hat, self.k_obs) * self.declared_gb:.2f}GiB{known}"


@runtime_checkable
class MemoryReader(Protocol):
    """Where the record tick gets memory figures. ``None`` from ``read`` means there is no figure (the pool is deferred)."""

    def observe(self, sample: MemorySample) -> None:
        """Called once per policy sample, under the governor's state lock."""

    def read(self, pool: Pool, unlanded: Mapping[Pool, int]) -> MemoryFigures | None:
        """Figures for *pool*; *unlanded* is how many records of each pool were admitted since the last reading and may still be landing."""


def declared_gb(pool: Pool) -> float:
    return INDEX_HEAVY_WORKING_SET_GB if pool is Pool.INDEX_HEAVY else INDEX_LIGHT_WORKING_SET_GB


class DeclaredMemoryReader:
    """The default ``MemoryReader`` (see the module docstring). Not thread-safe: the governor calls it under its state lock."""

    def __init__(self, committed: CommittedMemory | None = None) -> None:
        # What admitted records have yet to add comes from the ledger, so the memory is counted once (see ``committed_memory``).
        self._committed: CommittedMemory = committed if committed is not None else NoCommittedMemory()
        self._sample: MemorySample | None = None
        self._idle_gb: float | None = None
        self._ratio_tracker = RatioTracker(PRIOR_RATIO)  # the same class the ledger learns its ratio with, with its own history

    def observe(self, sample: MemorySample) -> None:
        self._sample = sample
        snap = sample.snapshot
        resident = _own_gb(snap)
        if resident is None:
            return
        if not any(sample.in_use.values()):
            # The idle reading is taken at a sample with nothing in use anywhere (index and parse pools alike): the governor takes one
            # when it is built, before any gate exists. A later such sample may only lower it (a build that still counted a previous
            # process's memory recovers); it never rises, which would count memory left behind as idle.
            self._idle_gb = resident if self._idle_gb is None else min(self._idle_gb, resident)
        if self._idle_gb is not None and snap.mem_baseline_bytes is not None:
            self._idle_gb = max(self._idle_gb, snap.mem_baseline_bytes / _GIB)
        k = self._ratio(0.0)
        self._ratio_tracker.update_decaying(PRIOR_RATIO if k is None else k, RATIO_DECAY)

    def read(self, pool: Pool, unlanded: Mapping[Pool, int]) -> MemoryFigures | None:
        sample = self._sample
        if sample is None or self._idle_gb is None:
            return None
        snap = sample.snapshot
        resident = _resident_gb(snap)
        if resident is None or not snap.mem_limit_bytes:
            return None
        workers = max(1, sample.worker_count)
        soft = MEM_SOFT * snap.mem_limit_bytes / _GIB
        owed_gb = workers * sum(unlanded.get(p, 0) * declared_gb(p) for p in INDEX_POOLS)
        k_obs = self._ratio(owed_gb)
        if k_obs is None:
            return None
        k = max(self._ratio_tracker.value, k_obs)
        reserved = workers * sum(sample.in_use.get(p, 0) * declared_gb(p) for p in INDEX_POOLS)
        static = soft - self._idle_gb - k * reserved  # every admitted record charged at its declared size, scaled by the ratio
        # What is left of the soft limit now, less what the records still landing will allocate (memory-based, so no ledger holds their
        # declared part).
        dynamic = soft - resident
        headroom = min(static, dynamic - workers * self._committed.outstanding_bytes(ratio=k) / _GIB)
        size = declared_gb(pool)
        return MemoryFigures(
            room=math.floor(headroom / workers / (k * size)),
            dynamic_headroom_gb=dynamic / workers,
            declared_gb=size,
            k_hat=self._ratio_tracker.value,
            k_obs=k_obs,
            idle_gb=self._idle_gb,
            used_gb=resident,
        )

    def _ratio(self, declared_unlanded_gb: float) -> float | None:
        sample = self._sample
        if sample is None or self._idle_gb is None:
            return None
        resident = _own_gb(sample.snapshot)
        if resident is None:
            return None
        workers = max(1, sample.worker_count)
        reserved = workers * sum(sample.in_use.get(p, 0) * declared_gb(p) for p in INDEX_POOLS)
        return observed_ratio(max(0.0, resident - self._idle_gb), reserved, declared_unlanded_gb)


def _own_gb(snap: ResourceSnapshot) -> float | None:
    """What the records and the idle footprint are learned from: the host's shortfall is room, not memory they hold."""
    own = snap.mem_own_bytes
    return None if own is None else own / _GIB


def _resident_gb(snap: ResourceSnapshot) -> float | None:
    resident = snap.mem_working_set_raw_bytes
    if resident is None:
        resident = snap.mem_working_set_bytes
    return None if resident is None else resident / _GIB
