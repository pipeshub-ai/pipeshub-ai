"""Slot leases: at most ``total_slots`` calls in flight per local endpoint in this process, each on a slot of its own.

A lease is the concurrency permit and the slot choice in one. A conversation gets back the slot it used last when it
is free, so its cached history is reused; otherwise the slot free the longest. When every slot is taken a call waits,
interactive chat before background work, first come first served within each. A lease held past its time to live is
taken back (its holder is gone), and that holder's late release does nothing.

A lease is a scheduling control, never an isolation control: conversations are kept apart by the salt alone
(``cache_params``), whatever slot they land on.

Leases are per process. Another process calling the same endpoint can land on a busy slot; llama.cpp then queues the
request until the slot frees, and the conversation salt keeps the two conversations' caches apart. The same holds for
``acquire_free``: it keeps a judge out of the way of this process's calls only. The first judge that calls a model needs
admission shared by every process on the endpoint (the query service, the harness worker, the model gateway).
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Final

AFFINITY_LIMIT: Final = 10_000
# Time to live of a lease whose holder names none.
DEFAULT_TTL_S: Final = 900.0
INTERACTIVE: Final = 0
BACKGROUND: Final = 1


@dataclass(frozen=True)
class Lease:
    slot: int
    generation: int
    waited_s: float
    # The slot last served another conversation (or none): the server holds nothing of this one there.
    fresh: bool = True


@dataclass
class _Slot:
    holder: int | None = None
    expires_at: float = 0.0
    released_at: float = 0.0
    conversation: str | None = None


@dataclass(order=True)
class _Waiter:
    priority: int
    seq: int
    conversation: str | None = field(compare=False)
    future: asyncio.Future[int] = field(compare=False)
    ttl_s: float = field(compare=False, default=DEFAULT_TTL_S)


class SlotLease:
    def __init__(self, total_slots: int, *, ttl_s: float = DEFAULT_TTL_S, clock: object = time.monotonic) -> None:
        if total_slots < 1:
            raise ValueError("a slot lease needs at least one slot")
        self.total_slots = total_slots
        self._ttl_s = ttl_s
        self._clock = clock  # type: ignore[assignment]
        self._slots = [_Slot() for _ in range(total_slots)]
        self._affinity: OrderedDict[str, int] = OrderedDict()
        self._waiters: list[_Waiter] = []
        self._generation = itertools.count(1)
        self._seq = itertools.count()
        self._fresh: dict[int, bool] = {}

    def _now(self) -> float:
        return self._clock()  # type: ignore[operator]

    def _reclaim_expired(self, now: float) -> None:
        for slot in self._slots:
            if slot.holder is not None and slot.expires_at <= now:
                slot.holder = None
                slot.released_at = now

    def _free_slot_for(self, conversation: str | None) -> int | None:
        # After a shrink, a holder on a slot past the new count still counts against it until it releases.
        if self.held() >= self.total_slots:
            return None
        if conversation is not None:
            preferred = self._affinity.get(conversation)
            if preferred is not None and preferred < self.total_slots and self._slots[preferred].holder is None:
                return preferred
        free = [i for i, slot in enumerate(self._slots[: self.total_slots]) if slot.holder is None]
        if not free:
            return None
        return min(free, key=lambda i: self._slots[i].released_at)

    def _take(self, index: int, conversation: str | None, now: float, ttl_s: float) -> int:
        generation = next(self._generation)
        slot = self._slots[index]
        self._fresh[generation] = conversation is None or slot.conversation != conversation
        slot.holder = generation
        slot.expires_at = now + ttl_s
        slot.conversation = conversation
        if conversation is not None:
            self._affinity[conversation] = index
            self._affinity.move_to_end(conversation)
            while len(self._affinity) > AFFINITY_LIMIT:
                self._affinity.popitem(last=False)
        return generation

    async def acquire(
        self, conversation: str | None, *, interactive: bool, timeout_s: float | None, ttl_s: float | None = None,
    ) -> Lease:
        """A free slot, held at most ``ttl_s`` (the pool's default when None), waiting at most ``timeout_s``. Raises
        ``TimeoutError`` when none frees in time."""
        ttl = self._ttl_s if ttl_s is None else ttl_s
        started = self._now()
        # A slot taken back here goes to the queue first: a later waiter may have no expiry left to wake it.
        self._grant_waiters(started)
        if not self._waiters:
            index = self._free_slot_for(conversation)
            if index is not None:
                generation = self._take(index, conversation, started, ttl)
                return Lease(index, generation, 0.0, self._fresh.pop(generation, True))
        future: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        waiter = _Waiter(INTERACTIVE if interactive else BACKGROUND, next(self._seq), conversation, future, ttl)
        heapq.heappush(self._waiters, waiter)
        deadline = None if timeout_s is None else started + timeout_s
        try:
            while not future.done():
                now = self._now()
                if deadline is not None and now >= deadline:
                    raise TimeoutError("no model slot freed in time")
                # Wake at the next lease expiry too: a holder that died never releases.
                expiry = min((s.expires_at for s in self._slots if s.holder is not None), default=None)
                waits = [t - now for t in (deadline, expiry) if t is not None]
                try:
                    await asyncio.wait_for(asyncio.shield(future), max(0.0, min(waits)) if waits else None)
                except TimeoutError:
                    self._grant_waiters(self._now())
            generation = future.result()
        except BaseException:
            if future.done() and not future.cancelled() and future.exception() is None:
                # Granted while we were being cancelled or timed out: hand it on.
                self._release_generation(future.result())
            else:
                future.cancel()
                self._drop_waiter(waiter)
            raise
        fresh = self._fresh.pop(generation, True)
        index = next((i for i, slot in enumerate(self._slots) if slot.holder == generation), None)
        if index is None:
            # The grant outlived its time to live before this waiter ran (a long stall) and was taken back: queue
            # again for the time left.
            left = None if deadline is None else deadline - self._now()
            if left is not None and left <= 0:
                raise TimeoutError("no model slot freed in time")
            lease = await self.acquire(conversation, interactive=interactive, timeout_s=left, ttl_s=ttl)
            return Lease(lease.slot, lease.generation, self._now() - started, lease.fresh)
        return Lease(index, generation, self._now() - started, fresh)

    def try_take(self, index: int, *, unused_only: bool = True, ttl_s: float | None = None) -> Lease | None:
        """Slot ``index`` if it is free and nobody waits for a slot (warming a slot never delays a call). With
        ``unused_only``, also only if no conversation has used it, so a warm-up never replaces one's history."""
        now = self._now()
        self._grant_waiters(now)
        if self._waiters or index >= self.total_slots or self._slots[index].holder is not None:
            return None
        if self.held() >= self.total_slots:
            return None
        if unused_only and self._slots[index].conversation is not None:
            return None
        slot = self._slots[index]
        generation = next(self._generation)
        slot.holder, slot.expires_at, slot.conversation = generation, now + (self._ttl_s if ttl_s is None else ttl_s), None
        return Lease(index, generation, 0.0)

    def acquire_free(self, *, ttl_s: float | None = None) -> Lease | None:
        """A slot for a call that must neither wait nor disturb a conversation's cached history (a judge of the extent
        seam), or None: when anyone waits for a slot, when every free slot holds a conversation, or, with three slots
        or more, when it would leave no call to be granted beside it (a chat call may use any free slot; after a
        shrink, a lease on a slot past the new count still takes one of the calls allowed). The slot holds no
        conversation while and after it is held, and no conversation's affinity moves."""
        now = self._now()
        self._grant_waiters(now)
        left = self.total_slots - self.held()
        if self._waiters or left < (2 if self.total_slots >= 3 else 1):
            return None
        free = [i for i, slot in enumerate(self._slots[: self.total_slots]) if slot.holder is None]
        empty = [i for i in free if self._slots[i].conversation is None]
        if not empty:
            return None
        index = min(empty, key=lambda i: self._slots[i].released_at)
        slot = self._slots[index]
        generation = next(self._generation)
        slot.holder, slot.expires_at, slot.conversation = generation, now + (self._ttl_s if ttl_s is None else ttl_s), None
        return Lease(index, generation, 0.0)

    def _drop_waiter(self, waiter: _Waiter) -> None:
        if waiter in self._waiters:
            self._waiters.remove(waiter)
            heapq.heapify(self._waiters)

    def renew(self, lease: Lease, ttl_s: float) -> None:
        """Hold ``lease`` for ``ttl_s`` more from now, if it was not taken back."""
        for slot in self._slots:
            if slot.holder == lease.generation:
                slot.expires_at = self._now() + ttl_s

    def release(self, lease: Lease) -> None:
        self._release_generation(lease.generation)

    def _release_generation(self, generation: int) -> None:
        self._fresh.pop(generation, None)
        now = self._now()
        for slot in self._slots:
            if slot.holder == generation:
                slot.holder = None
                slot.released_at = now
                break
        self._grant_waiters(now)

    def _grant_waiters(self, now: float) -> None:
        self._reclaim_expired(now)
        while self._waiters:
            waiter = self._waiters[0]
            if waiter.future.done():
                heapq.heappop(self._waiters)
                continue
            index = self._free_slot_for(waiter.conversation)
            if index is None:
                return
            heapq.heappop(self._waiters)
            waiter.future.set_result(self._take(index, waiter.conversation, now, waiter.ttl_s))

    def held(self) -> int:
        return sum(1 for slot in self._slots if slot.holder is not None)

    def resize(self, total_slots: int) -> None:
        """The endpoint now has ``total_slots`` (a re-probe). Leases held keep their slots; a slot past a smaller count
        is no longer granted, and its holder counts against the new count until it releases."""
        if total_slots < 1:
            raise ValueError("a slot lease needs at least one slot")
        self.total_slots = total_slots
        self._slots.extend(_Slot() for _ in range(total_slots - len(self._slots)))
        self._grant_waiters(self._now())


_registry_lock = threading.Lock()
_registry: dict[tuple[str, int], SlotLease] = {}


def lease_for(endpoint: str, total_slots: int) -> SlotLease:
    """This event loop's lease for ``endpoint`` (its waiters are futures of that loop), resized in place when the
    endpoint's slot count changes (a re-probe), so the leases it holds are kept. Each holder names its own time to
    live when it acquires."""
    key = (endpoint, id(asyncio.get_running_loop()))
    with _registry_lock:
        lease = _registry.get(key)
        if lease is None:
            lease = _registry[key] = SlotLease(total_slots)
        elif lease.total_slots != total_slots:
            lease.resize(total_slots)
        return lease


def reset_for_tests() -> None:
    with _registry_lock:
        _registry.clear()
