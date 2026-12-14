"""Time-ordered UUIDs for the ids that key the busiest graph indexes (records, virtual records, and so the stage states and mappings keyed on them).

A random UUID lands every new row at a random leaf of every B-tree it is in, so each of those indexes is entirely hot. A UUID whose first 48 bits
are the creation time in milliseconds (the layout of RFC 9562 UUIDv7) lands on the right edge instead, and an "after this id" sweep reads rows
oldest first. The string form is an ordinary UUID: every store, schema and reader that takes a UUID takes it. Ids already stored keep their
values; only rows created from now on are ordered.

Within one millisecond ids are ordered by a counter, and a clock that moves back does not move the ids back (the last timestamp is kept).
"""
from __future__ import annotations

import os
import threading
import time
import uuid


class _Clock:
    """The last millisecond handed out and the counter within it, under one lock."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last_ms = 0
        self.counter = 0


_clock = _Clock()
_COUNTER_MAX = (1 << 12) - 1


def new_time_ordered_id() -> str:
    """A UUID string that sorts by creation time (and then by the order of calls in this process)."""
    with _clock.lock:
        now = time.time_ns() // 1_000_000
        if now > _clock.last_ms:
            _clock.last_ms, _clock.counter = now, int.from_bytes(os.urandom(2), "big") & 0x3FF     # a random start leaves room to count up
        else:
            _clock.counter += 1
            if _clock.counter > _COUNTER_MAX:         # more than 4,095 in one millisecond: borrow the next one
                _clock.last_ms, _clock.counter = _clock.last_ms + 1, 0
        ms, counter = _clock.last_ms, _clock.counter
    rand = int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1)
    value = (ms & ((1 << 48) - 1)) << 80 | 0x7 << 76 | counter << 64 | 0b10 << 62 | rand
    return str(uuid.UUID(int=value))
