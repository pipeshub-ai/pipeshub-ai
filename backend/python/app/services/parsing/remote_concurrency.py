"""How many parses one indexing process may have in flight against the remote parsing service.

With ``USE_PARSING_SERVICE=true`` the parse runs in another pod, so the indexing pod's own CPUs
say nothing about how many it can drive. ``PARSING_SERVICE_CONCURRENCY`` sets that number; unset
(the default) keeps the CPU-derived governor slots. It sizes the parse admission, the cluster
parse lease, the index permits that hold a parse (``lift_ceilings``) and the client's connection
pool. Local memory and download gates are untouched.

The service's own 429s size the parse admission (``RemoteParseSlots``): the places shrink on a 429 and
grow back once it stops. They do not narrow the index pools, which the model providers' throttles and this
process's CPU and memory size.
"""
from __future__ import annotations

import asyncio
import contextlib
import math
import os
import time
from collections import deque
from typing import TYPE_CHECKING

from app.services.resource_governor.models import Ceilings
from app.services.resource_governor.policy import (
    INDEX_HEADROOM,
    INDEX_HEAVY_MAX_SHARE,
    INDEX_MIN_PER_TIER,
)

if TYPE_CHECKING:
    from collections.abc import Callable

PARSING_SERVICE_CONCURRENCY_ENV = "PARSING_SERVICE_CONCURRENCY"


def remote_parse_concurrency() -> int | None:
    """The configured remote parse concurrency, or ``None`` when parsing is local or it is unset."""
    if os.getenv("USE_PARSING_SERVICE", "false").lower() != "true":
        return None
    try:
        value = int((os.getenv(PARSING_SERVICE_CONCURRENCY_ENV) or "").strip())
    except ValueError:
        return None
    return value if value > 0 else None


def lift_ceilings(ceilings: Ceilings, concurrency: int, env_index: int | None = None) -> Ceilings:
    """*ceilings* raised (never lowered) to hold *concurrency* remote parses and the records around them.

    An explicit ``MAX_CONCURRENT_INDEXING`` (*env_index*) is the operator's total in-flight budget and
    still holds after the raise, split between the tiers as ``resolve_ceilings`` splits it; a parse
    ceiling is never above its index tier. The cluster parse lease is not taken from these ceilings:
    ``parse_ceiling`` sizes it to *concurrency* itself.
    """
    index = math.ceil(concurrency * INDEX_HEADROOM)
    index_heavy = max(ceilings.index_heavy, index)
    index_light = max(ceilings.index_light, index)
    heavy = max(ceilings.heavy, concurrency)
    light = max(ceilings.light, concurrency)
    if env_index is not None:
        allowed = max(1, env_index)
        if index_heavy + index_light > allowed:
            light_reserve = min(INDEX_MIN_PER_TIER, index_light, allowed // 2)
            heavy_cap = max(1, int(allowed * INDEX_HEAVY_MAX_SHARE))
            index_heavy = min(index_heavy, allowed - light_reserve, heavy_cap)
            index_light = min(index_light, allowed - index_heavy)
        heavy = max(1, min(heavy, index_heavy))
        light = max(1, min(light, index_light)) if index_light else 1
    return Ceilings(heavy=heavy, light=light, index_heavy=index_heavy, index_light=index_light)


# A 429 from the parsing service means it is at capacity now, and its capacity can change. It sizes these places and
# nothing else: the index pools are sized by CPU, memory and the model providers.
THROTTLE_CUT_FACTOR = 0.75
# One cut per congestion event: the calls already in flight keep getting 429s while they wait out their retries.
THROTTLE_COOLDOWN_SECONDS = 5.0
# Quiet this long since the last 429 (or the last step up), the places grow by a quarter (at least one), once for every
# whole interval that has passed, so a quiet spell with no caller still counts.
GROW_INTERVAL_SECONDS = 5.0
GROW_FRACTION = 0.25
MIN_REMOTE_PLACES = 1
# A waiter re-checks growth this often, because growth is read off the clock and not announced.
_WAITER_TICK_SECONDS = 1.0


class RemoteParseSlots:
    """The process's admission for remote parses, one permit per call in flight.

    *size* is the most it may hold (``PARSING_SERVICE_CONCURRENCY``); ``limit`` is what it admits now. A 429 from the
    parsing service cuts the limit (``on_throttled``) and quiet time grows it back, so the calls follow what the
    service can take.

    A waiter from the priority lane is served ahead of every queued bulk waiter (each queue is FIFO),
    as the local gate does, so an interactive parse never waits out a backlog of bulk ones; the total
    in flight still never exceeds the limit.
    """

    def __init__(self, size: int, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.size = size
        self._clock = clock
        self._limit = size
        self._in_use = 0
        self._last_throttle = -math.inf
        self._last_cut = -math.inf
        self._last_grow = -math.inf
        self._waiters: deque[tuple[asyncio.Future[None], bool, float | None]] = deque()  # future, priority, deadline (loop time)

    @property
    def limit(self) -> int:
        self._grow()
        return self._limit

    @property
    def in_use(self) -> int:
        return self._in_use

    def on_throttled(self) -> None:
        """The parsing service answered 429. Cuts the limit once per congestion event; any 429 holds growth.

        Plain attribute writes only: the client reports from its own loop, the admission reads on another."""
        self._grow()  # the cut is from the width the quiet time since the last 429 had regrown to, whether or not anyone read ``limit``
        now = self._clock()
        self._last_throttle = now
        if now - self._last_cut < THROTTLE_COOLDOWN_SECONDS:
            return
        self._last_cut = now
        self._limit = max(MIN_REMOTE_PLACES, math.floor(self._limit * THROTTLE_CUT_FACTOR))

    def _grow(self) -> None:
        if self._limit >= self.size:
            return
        now = self._clock()
        since = max(self._last_throttle, self._last_grow)
        steps = int((now - since) // GROW_INTERVAL_SECONDS)
        for _ in range(steps):
            self._limit = min(self.size, self._limit + max(1, math.ceil(self._limit * GROW_FRACTION)))
            if self._limit >= self.size:
                break
        if steps:
            self._last_grow = since + steps * GROW_INTERVAL_SECONDS

    def _dispatch(self) -> None:
        """Hand free places to the waiters at the head of the queue."""
        while self._waiters and self._in_use < self.limit:
            future, _, deadline = self._waiters.popleft()
            if future.done():
                continue
            if deadline is not None and future.get_loop().time() >= deadline:
                future.cancel()  # out of time: its caller is refused, whichever waiter's turn or growth reached it first
                continue
            self._in_use += 1
            future.set_result(None)

    async def acquire(self, timeout: float | None, *, priority: bool = False) -> bool:
        if not self._waiters and self._in_use < self.limit:
            self._in_use += 1
            return True
        loop = asyncio.get_running_loop()
        future: asyncio.Future[None] = loop.create_future()
        deadline = None if timeout is None else loop.time() + timeout
        entry = (future, priority, deadline)
        if priority:
            # Behind earlier priority waiters, ahead of every bulk one.
            position = sum(1 for _, is_priority, _ in self._waiters if is_priority)
            self._waiters.insert(position, entry)
        else:
            self._waiters.append(entry)
        try:
            while not future.done():
                left = None if deadline is None else deadline - loop.time()
                if left is not None and left <= 0:
                    self._discard(entry, future)
                    return False
                await asyncio.wait({future}, timeout=_WAITER_TICK_SECONDS if left is None else min(left, _WAITER_TICK_SECONDS))
                self._dispatch()  # a waiter that is out of time is refused there, never granted
        except BaseException:
            self._discard(entry, future)
            raise
        return not future.cancelled()

    def _discard(self, entry: tuple[asyncio.Future[None], bool, float | None], future: asyncio.Future[None]) -> None:
        """Drop a waiter that gave up; a permit it was already handed goes to the next one."""
        if future.done() and not future.cancelled():
            self.release()
            return
        future.cancel()
        with contextlib.suppress(ValueError):
            self._waiters.remove(entry)

    def release(self) -> None:
        self._in_use -= 1
        self._dispatch()


_slots: RemoteParseSlots | None = None


def remote_parse_slots(size: int) -> RemoteParseSlots:
    """The process-wide slots, rebuilt when the configured size changes."""
    global _slots  # noqa: PLW0603
    if _slots is None or _slots.size != size:
        _slots = RemoteParseSlots(size)
    return _slots


def remote_parse_places() -> int | None:
    """The places admitted now (at most ``remote_parse_concurrency``), or ``None`` when parsing is local."""
    size = remote_parse_concurrency()
    return None if size is None else remote_parse_slots(size).limit


def note_parsing_service_throttle() -> None:
    """The parsing service answered 429: it sizes the remote places, and does not touch the index pools."""
    if (size := remote_parse_concurrency()) is not None:
        remote_parse_slots(size).on_throttled()


def reset_remote_parse_slots() -> None:
    global _slots  # noqa: PLW0603
    _slots = None
