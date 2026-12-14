"""Free memory reserved by records too big for the governor's count limits.

The gates count records, and the policy sizes each index pool by what free
memory holds of an *assumed* record (``INDEX_*_WORKING_SET_GB``). A record far
above that, a page carrying hundreds of megabytes of images, was admitted like
any other, and a few of them in flight together outgrew the container. Such a
record reserves what it is expected to hold out of the free memory the
governor last measured, and waits while that is spoken for.
"""
from __future__ import annotations

import asyncio
import contextlib
from collections import deque

from app.services.resource_governor.gate import _Waiter
from app.services.resource_governor.kinds import ParseKind, permit_excess_bytes
from app.services.resource_governor.models import ParseTier
from app.services.resource_governor.policy import (
    INDEX_HEAVY_WORKING_SET_GB,
    INDEX_LIGHT_WORKING_SET_GB,
    HeavyWorkingSet,
)
from app.services.resource_governor.shape_estimate import (
    EXCLUSIVE_SHARE,
    Basis,
    Column,
    Estimate,
    RecordNeedsMoreMemory,
    RecordShape,
    estimate,
)
from app.utils.spool import spool_threshold_bytes

# A record's own peak as a multiple of its size. A web page of inline photos,
# the worst case measured, peaks at 2.5x (its bytes and text while its images
# are shrunk); rounded up for the formats not measured. Images fetched while a
# page is parsed are not in its size: the per-record image budget bounds those.
RECORD_MEMORY_FACTOR = 4
_GIB = 1024 ** 3
# Between re-checks of a waiter nobody woke; a new limit is set from another
# thread and does not wake anyone.
_RECHECK_SECONDS = 1.0
# Most estimates a stats() call lists (a busy node holds few big reservations).
_MAX_TRACKED_SHOWN = 50


def _assumed_bytes(tier: ParseTier) -> float:
    return (INDEX_HEAVY_WORKING_SET_GB if tier is ParseTier.HEAVY else INDEX_LIGHT_WORKING_SET_GB) * _GIB


def record_memory_cost(tier: ParseTier, size_bytes: int | None) -> int:
    """Bytes a record reserves: its estimate when that is above what the
    governor already assumes a record of its tier holds, else 0."""
    if not size_bytes:
        return 0
    estimate = size_bytes * RECORD_MEMORY_FACTOR
    assumed = (INDEX_HEAVY_WORKING_SET_GB if tier is ParseTier.HEAVY else INDEX_LIGHT_WORKING_SET_GB) * _GIB
    return estimate if estimate > assumed else 0


def shaped_cost(
    tier: ParseTier,
    size_bytes: int | None,
    base_cost: int,
    shape: RecordShape,
    *,
    workers_charged: bool,
    budget_limit: int | None,
    refusal_memory: tuple[int, int] | None,
) -> tuple[int, Estimate | None, bool]:
    """A spooled record's reservation from the measured relation (``shape_estimate``), the estimate it came
    from, and whether it is exclusive; ``(base_cost, None, False)`` when the record is not spooled, below the spool
    threshold, or of a reader the table does not cover (shown as ``unshaped``).

    Never below *base_cost* (the flat rule). At the parse stage a scanned text record whose unmargined estimate
    plus idle baseline is above its reader's fraction of the memory limit raises ``RecordNeedsMoreMemory``.
    A reservation above half the budget is exclusive: the budget admits nothing beside it until it is released,
    whatever the limit becomes meanwhile (``MemoryBudget``).
    """
    if not size_bytes or size_bytes <= 0:
        return base_cost, None, False
    if shape.stage == "download":
        if size_bytes < spool_threshold_bytes():
            return base_cost, None, False
        basis = Basis.SIZE_ONLY
    elif not shape.spooled:
        return base_cost, None, False
    else:
        basis = Basis.SCANNED if shape.density is not None else Basis.DENSE_END
    column = Column.PARENT if workers_charged else Column.TREE
    est = estimate(shape.reader, size_bytes, shape.density, basis=basis, column=column)
    if est is None:
        return base_cost, None, False
    if shape.stage == "parse" and refusal_memory is not None:
        limit, idle = refusal_memory
        refusal = est.refusal(size_bytes, idle, limit)
        if refusal is not None:
            raise RecordNeedsMoreMemory(refusal)
    cost = max(base_cost, int(max(0.0, est.reservation_bytes - _assumed_bytes(tier))))
    return cost, est, bool(budget_limit) and cost > EXCLUSIVE_SHARE * budget_limit


def kind_reservation_cost(
    tier: ParseTier, size_bytes: int | None, kind: ParseKind | None, working_set: HeavyWorkingSet | None
) -> int:
    """Bytes a record reserves before its parse permit: its file estimate, or the part of its kind's
    parent working set that the permit's base does not cover, whichever is larger.

    Max, not sum: the file bytes are part of the kind's working set. Reserved here and not after the
    permit, so no record waits for memory while it holds a permit. Zero extra unless the permit's
    base is the measured one, so with the old constant the cost is ``record_memory_cost`` exactly.
    """
    cost = record_memory_cost(tier, size_bytes)
    if kind is None or working_set is None:
        return cost
    # A light record holds no permit; what the pool already assumes it holds is its base.
    base_gb = working_set.gb if tier is ParseTier.HEAVY else INDEX_LIGHT_WORKING_SET_GB
    return max(cost, permit_excess_bytes(kind, base_gb, working_set.source, size_bytes))


class MemoryBudget:
    """A budget of bytes, bound to the event loop that first waits on it.
    ``limit`` comes from the governor's samples; with none (memory unknown)
    every reservation is admitted.

    A sample of free memory already lacks what running records have
    allocated, so a running record counts twice: there and in its
    reservation. That is on purpose: a record admitted since the last sample
    has allocated nothing yet, and nothing tells how much of its reservation
    a running record has used. Big records run fewer at a time than memory
    would hold, never more.

    Waiters are served first come, first served, except that one already
    holding its content (a record that downloaded before it could reserve)
    goes ahead of those holding none: its memory is in use either way, and
    running it first frees it soonest. Under ``PARSE_ADMISSION=classes`` a small
    record's reservation (``ahead``) also goes ahead of big ones that hold no
    content, in arrival order among its own kind. When nothing is reserved the
    head is admitted whatever it needs, so no record waits for ever: no running
    record would free memory, and the content other waiters hold only goes when
    they run or give up.

    Known limit of ``ahead``: while small reservations keep arriving and
    overlapping, the budget never returns to nothing reserved, so a big record
    that does not fit waits (its own timeout hands it back, uncounted, with its
    first-wait time kept). There is no aging rule here: ageing is applied at the
    class gate before a record reaches this budget.
    """

    def __init__(self) -> None:
        self.limit: int | None = None
        self._reserved = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._waiters: deque[_Waiter] = deque()
        # What each waiter already holds, and their total, counted against
        # everyone else. stats() reads the total from another thread, so it
        # is kept as one int rather than summed over the dict.
        self._held_by: dict[_Waiter, int] = {}
        # Waiters queued with ``ahead``: served after those holding content, before the rest, in arrival order.
        self._ahead: set[_Waiter] = set()
        self._held = 0
        # What each reserving record is estimated to need, for stats(): token -> a few scalars, no identifiers.
        self._tracked: dict[int, dict[str, object]] = {}
        # Reservations held exclusively: while one is, nothing else is admitted. A state, not a charge equal to the
        # limit, because the limit moves with every sample and a raised one would let others in beside it.
        self._exclusive = 0

    def track(self, token: int, info: dict[str, object]) -> None:
        self._tracked[token] = info

    def untrack(self, token: int) -> None:
        self._tracked.pop(token, None)

    def _fits(self, nbytes: int, held: int, *, exclusive: bool = False, own: int = 0, own_exclusive: bool = False) -> bool:
        """*own* (and *own_exclusive*) is what the caller already holds when it resizes its reservation."""
        if self._exclusive - own_exclusive > 0:
            return False
        if exclusive:
            return self._reserved - own == 0
        if self.limit is None or self._reserved == 0:
            return True
        # The caller's own held bytes are part of *nbytes*, not in addition to it.
        return self._reserved + self._held - held + nbytes <= self.limit

    def _enqueue(self, waiter: _Waiter, held: int, ahead: bool = False) -> None:  # noqa: FBT001, FBT002
        position = len(self._waiters)
        # Order: records holding their content, then small reservations under PARSE_ADMISSION=classes (*ahead*),
        # then the rest; each group in arrival order.
        if held:
            position = next((i for i, w in enumerate(self._waiters) if not self._held_by[w]), position)
        elif ahead:
            position = next(
                (i for i, w in enumerate(self._waiters) if not self._held_by[w] and w not in self._ahead), position
            )
        if ahead and not held:
            self._ahead.add(waiter)
        self._waiters.insert(position, waiter)
        self._held_by[waiter] = held
        self._held += held

    async def reserve(
        self, nbytes: int, timeout: float | None = None, *, held: int = 0, ahead: bool = False, exclusive: bool = False
    ) -> bool:
        """Reserve *nbytes*; False if *timeout* passed first.

        *held* is what the caller already holds and is part of *nbytes*: a
        record that reserves after its download. It counts against the budget
        while the caller waits, so waiting records cannot hide their buffers
        between the governor's samples.

        *exclusive* waits until nothing else is reserved, and admits nothing beside it until it is released with
        ``release(..., exclusive=True)``.
        """
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif loop is not self._loop:
            raise RuntimeError("MemoryBudget is bound to another event loop")
        if not self._waiters and self._fits(nbytes, 0, exclusive=exclusive):
            self._take(nbytes, exclusive)
            return True
        deadline = None if timeout is None else loop.time() + timeout
        waiter = _Waiter(loop)
        self._enqueue(waiter, held, ahead)
        try:
            while True:
                if self._waiters[0] is waiter and self._fits(nbytes, held, exclusive=exclusive):
                    self._take(nbytes, exclusive)
                    return True
                remaining = None if deadline is None else deadline - loop.time()
                if remaining is not None and remaining <= 0:
                    return False
                await waiter.wait(_RECHECK_SECONDS if remaining is None else min(_RECHECK_SECONDS, remaining))
        finally:
            self._held -= self._held_by.pop(waiter, 0)
            self._ahead.discard(waiter)
            with contextlib.suppress(ValueError):
                self._waiters.remove(waiter)
            self._wake_head()

    def try_reserve(self, nbytes: int, *, exclusive: bool = False, own: int = 0, own_exclusive: bool = False) -> bool:
        """Reserve *nbytes* more now or not at all: never waits, and never passes a queued waiter. *own* and
        *own_exclusive* are the caller's current reservation, which the new one (*exclusive* or not) replaces."""
        if not self._waiters and self._fits(nbytes, 0, exclusive=exclusive, own=own, own_exclusive=own_exclusive):
            self._take(nbytes, exclusive)
            if own_exclusive:
                self._exclusive -= 1
            return True
        return False

    def _take(self, nbytes: int, exclusive: bool) -> None:  # noqa: FBT001
        self._reserved += nbytes
        if exclusive:
            self._exclusive += 1

    def release(self, nbytes: int, *, exclusive: bool = False) -> None:
        self._reserved = max(0, self._reserved - nbytes)
        if exclusive:
            self._exclusive = max(0, self._exclusive - 1)
        self._wake_head()

    def _wake_head(self) -> None:
        if self._waiters:
            self._waiters[0].wake()

    def stats(self) -> dict[str, object]:
        stats: dict[str, object] = {
            "limit_bytes": self.limit,
            "reserved_bytes": self._reserved,
            "waiting": len(self._waiters),
            "waiting_held_bytes": self._held,
        }
        if self._tracked:  # absent while nothing is reserved, so an idle governor reports what it always did
            stats["estimates"] = list(self._tracked.values())[:_MAX_TRACKED_SHOWN]
        return stats
