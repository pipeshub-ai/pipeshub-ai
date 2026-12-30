"""What one try at a Redis leader lease came to."""
from __future__ import annotations

import enum


class LeaseOutcome(enum.Enum):
    HELD = "held"
    NOT_HELD = "not_held"
    # Redis refused the lease script because it is at ``maxmemory`` with a policy that never evicts, so a lapsed lease
    # cannot be created. Nobody holds it: the outcome says nothing about whether another replica is working.
    MEMORY_CAPPED = "memory_capped"

    def __bool__(self) -> bool:
        # Every member would be truthy, so ``if not await lock.acquire():`` would treat "not held" as held.
        msg = "LeaseOutcome has no truth value: compare it with `is LeaseOutcome.HELD` (or use try_acquire())"
        raise TypeError(msg)
