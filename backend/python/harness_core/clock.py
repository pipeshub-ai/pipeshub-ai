"""Clock port shared by leases, deadlines, timers and TTLs."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from types import ModuleType


def suspend_aware_clock_id(clock: ModuleType = time) -> int | None:
    """The ``clock_gettime`` id that keeps counting through suspend; None where there is none.

    Windows has neither clock id nor ``clock_gettime``: reading ``time.CLOCK_MONOTONIC`` there
    raised at import and stopped every service that imports this module from starting.
    """
    return getattr(clock, "CLOCK_BOOTTIME", getattr(clock, "CLOCK_MONOTONIC", None))


_SUSPEND_AWARE_CLOCK_ID = suspend_aware_clock_id()


class Clock(Protocol):
    def now(self) -> datetime:
        """Wall-clock time (UTC). May jump; never use it for durations."""
        ...

    def monotonic(self) -> float:
        """Seconds; stops while the host is suspended."""
        ...

    def suspend_aware(self) -> float:
        """Seconds; keeps counting while the host is suspended.

        Lease self-fencing must use this: a worker that slept through its
        lease has lost it even though ``monotonic()`` barely moved.
        """
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(tz=UTC)

    def monotonic(self) -> float:
        return time.monotonic()

    def suspend_aware(self) -> float:
        # Linux CLOCK_MONOTONIC stops during suspend, BOOTTIME does not; on
        # macOS CLOCK_MONOTONIC already includes sleep.
        if _SUSPEND_AWARE_CLOCK_ID is None:
            # Windows, as app/modules/transformers/stored_write.py's boottime() does.
            return time.monotonic()
        return time.clock_gettime(_SUSPEND_AWARE_CLOCK_ID)


class StoreTime:
    """The journal's clock (DB time) as one attempt reads it: the store's reading at the claim, carried forward on
    this process's suspend-aware clock (R-8, CH-14).

    A run's deadline and a yield's ``notBefore`` are instants on the store's clock. Read against this node's wall
    clock, a stepped or skewed clock would end a run early, or park its retry for as long as the step. ``store_ms``
    ``None`` (a journal that names no reading) falls back to the wall clock."""

    def __init__(self, clock: Clock, *, store_ms: int | None, at: float) -> None:
        self._clock = clock
        self._store_ms = store_ms
        self._at = at

    def now_s(self) -> float:
        """Epoch seconds on the store's clock."""
        if self._store_ms is None:
            return self._clock.now().timestamp()
        return self._store_ms / 1000 + (self._clock.suspend_aware() - self._at)

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.now_s(), tz=UTC)
