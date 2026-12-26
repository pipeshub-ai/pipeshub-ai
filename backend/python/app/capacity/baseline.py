"""What the container's running services already hold, fed to the member ledger as its baseline.

The ledger admits a unit when ``mem_total - baseline - charged - excess`` covers the unit's estimate. Without a baseline every
reservation is checked against the whole container as if the services held nothing.

The baseline is the container's ``anon + shmem`` (``memory.stat``) less the memory the ledger's own live units hold:

    baseline = max(anon + shmem - held, floor)

* ``held`` is each live unit's observed RSS, else its estimate (:meth:`MemberBudget.held_bytes`). Running work is in ``anon`` and
  also in the ledger's charge, so it is taken off here; without that the baseline would rise with the work and never fall back.
* ``floor`` is the last reading taken while nothing was held and no parse worker was resident (a warm worker keeps its memory for
  up to a minute after its job ended, with no charge in the ledger, so a reading with one in it is not the services' memory). It keeps a unit that uses less than its estimate from lowering the
  baseline under what the services hold at rest.
  The floor is kept in the controller's persisted state (``STATE_KEY``), so a controller elected after a crash or a stall starts
  from it instead of from nothing. A fresh container has none and takes its first reading.
* Until the first idle reading there is no floor (a restart into a queue). ``held`` is then only the units' estimates, so
  ``anon + shmem - held`` falls under the services' memory; the baseline is ``anon + shmem`` whole until an idle reading arrives, and
  no refresh runs: a floor is only ever armed from an idle reading or a persisted one. Over-reading is the safe side here.
* While work never lets the ledger go idle the floor is refreshed every ``REFRESH_S``: it rises to the smallest
  ``anon + shmem - held`` seen in that window, and is never lowered by it (``REFRESH_MARGIN_BYTES`` is 0: with units below their
  estimate that figure is under what the services hold, so only an idle reading may lower the floor).
* Never ``memory.current``: it counts page cache, which the kernel takes back under pressure.

Without a cgroup v2 ``memory.stat`` nothing is set and the ledger behaves as before (baseline 0); one line is logged.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Protocol

from app.capacity import cgroup

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_LOG = logging.getLogger(__name__)
# A change smaller than this is not written: a write wakes the ledger's waiters.
MIN_STEP_BYTES = 16 * 2**20
# The key of the floor, ``[bytes, taken at in ms]``, in the controller's persisted state.
STATE_KEY = "bf"
# Refresh window of a floor that no idle reading has renewed. It is long enough to hold many controller ticks (5 to 15 s) and
# a heavy parse (one to two minutes), so one transient is not the window, and short enough that a backlog that never lets the
# ledger idle (hours) learns what the services grew to within a few windows.
REFRESH_S = 600.0
# How far a refresh may lower the floor. Zero: see the module note.
REFRESH_MARGIN_BYTES = 0


class _Ledger(Protocol):
    def held_while(self, read: Callable[[], Any]) -> tuple[int, Any]: ...

    def set_baseline(self, baseline_ws: int, *, epoch: int | None = None) -> bool: ...


def compute_baseline(resident: int, held: int, floor: int) -> int:
    """``max(resident - held, floor)``, never negative."""
    return max(0, resident - max(0, held), floor)


class BaselineTracker:
    """Reads the container's resident memory and publishes the ledger's baseline. Call :meth:`update` on the controller's tick."""

    def __init__(self, ledger: _Ledger, reader: Callable[[], int | None] = cgroup.memory_resident_v2,
                 clock: Callable[[], float] = time.time, resident_workers: Callable[[], int] | None = None) -> None:
        self._ledger = ledger
        self._reader = reader
        # How many warm workers the container holds that the ledger does not charge; ``None`` means there are none to count.
        self._resident_workers = resident_workers
        self._clock = clock
        self.floor = 0
        self.floor_ms = 0
        self.baseline = 0
        self._published = False
        self._logged_missing = False
        self._window_start = 0.0
        self._window_min: int | None = None

    def seed(self, state: Mapping[str, Any] | None) -> None:
        """Take the floor a previous controller persisted; none (a fresh container) leaves the first reading to set it."""
        self._published, self.baseline = False, 0  # a new leadership writes its first value whatever the last epoch wrote
        raw = (state or {}).get(STATE_KEY)
        try:
            floor, taken_ms = int(raw[0]), int(raw[1])
        except (TypeError, ValueError, IndexError, KeyError):
            return
        if floor > 0:
            self.floor, self.floor_ms = floor, max(0, taken_ms)
            self._window_start = self._clock()  # the window starts at the takeover: one tick of a stale floor is not a window
            self._window_min = None

    def persist(self, state: dict[str, Any]) -> dict[str, Any]:
        """``state`` with the floor added, for the controller's beat."""
        if self.floor > 0:
            state[STATE_KEY] = [self.floor, self.floor_ms]
        return state

    def _set_floor(self, value: int, now: float) -> None:
        self.floor, self.floor_ms = value, int(now * 1000)
        self._window_start, self._window_min = now, None

    def _workers(self) -> int:
        """The resident workers, read outside the ledger lock (it opens files and waits on other processes' locks, which the lock must not).
        A count that cannot be had is not zero: it reads as one, so the sample is not idle."""
        if self._resident_workers is None:
            return 0
        try:
            return max(0, int(self._resident_workers()))
        except Exception:
            return 1

    def update(self, epoch: int | None = None) -> int | None:
        """Publish the baseline (fenced to ``epoch`` when given); the value, or ``None`` when the container's memory cannot be read (nothing is changed)."""
        # Idle means nothing was held while the memory was read: both are taken under the ledger lock, since a unit can reserve,
        # allocate and release between two separate reads.
        # The workers are counted either side of the locked read: one that was resident at either end makes the sample not idle.
        before = self._workers()
        held, resident = self._ledger.held_while(self._reader)
        held = max(0, held)
        workers = max(before, self._workers())
        if resident is None:
            if not self._logged_missing:
                self._logged_missing = True
                _LOG.warning("capacity baseline: no cgroup v2 memory.stat; the memory ledger runs without a baseline")
            return None
        now = self._clock()
        if held <= 0 and workers <= 0:
            self._set_floor(resident, now)
        elif self.floor > 0:
            seen = max(0, resident - held)
            self._window_min = seen if self._window_min is None else min(self._window_min, seen)
            if self._window_start == 0.0:
                self._window_start = now
            elif now - self._window_start >= REFRESH_S:
                self._set_floor(max(self._window_min, self.floor - REFRESH_MARGIN_BYTES), now)
        # Without a floor no idle reading has been taken (a restart into a queue): ``held`` is the units' estimates, which exceed what
        # they use, so ``resident - held`` falls under the services' memory and can reach 0. The reading stays whole until an idle one
        # arrives: the work is counted twice (safe) rather than the services read as smaller than they are.
        value = compute_baseline(resident, held if self.floor > 0 else 0, self.floor)
        needs_write = not self._published or abs(value - self.baseline) >= MIN_STEP_BYTES
        if needs_write and self._ledger.set_baseline(value, epoch=epoch):  # a write a newer controller fenced is not cached as published
            self.baseline = value
            self._published = True
        return value
