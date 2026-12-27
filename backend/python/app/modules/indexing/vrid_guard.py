"""The one lock on a virtual record shared by everything that writes, attaches to, or lets go of it.

It is the lease ``vrid:<org>:<vrid>`` that the point writers already hold (``hold_virtual_record``). A delete holds it from its
graph read of the holders to its last delete, and a duplicate attach from its re-read of the twin to its status write. So an attach
lands either before the delete reads the holders (and is seen as one) or after the delete (and finds no points, so the record is
indexed itself).

Lock order: a record's own lease first, then virtual record leases. A task that holds one virtual record's lease never waits for
another's: a single guard taken under another one does not wait, and a batch only takes the leases that are free. Every wait is
bounded, so a busy lease ends in a ``VirtualRecordBusy`` (the delivery goes back without counting an attempt), never a deadlock.

A lease store that cannot be reached raises as it is: nothing is deleted, and the event is retried.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import weakref
from contextvars import ContextVar
from typing import TYPE_CHECKING, TypeVar

from app.modules.pipeline.leases import HeldLeases, LeaseHandle, RecordBusy
from app.services.messaging.config import messaging_env

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Iterator, Sequence

    from app.modules.pipeline.leases import RecordLeases

_T = TypeVar("_T")

logger = logging.getLogger(__name__)

# The (org, virtual record) pairs whose guard this task is inside: a nested guard of one of them takes nothing again.
_GUARDED: ContextVar[frozenset[tuple[str, str]]] = ContextVar("vrid_guarded", default=frozenset())

# Without a lease manager (one process, no distributed concurrency) the guard is a lock per event loop and virtual record.
_local_locks: weakref.WeakValueDictionary[tuple[int, str, str], asyncio.Lock] = weakref.WeakValueDictionary()
_warned_local = False


def lease_key(org_id: str, virtual_record_id: str) -> str:
    return f"vrid:{org_id}:{virtual_record_id}"


def is_guarded(org_id: str | None, virtual_record_id: str | None) -> bool:
    return bool(org_id and virtual_record_id) and (org_id, virtual_record_id) in _GUARDED.get()


@contextlib.contextmanager
def guarded_scope(org_id: str, virtual_record_ids: Sequence[str]) -> Iterator[None]:
    token = _GUARDED.set(_GUARDED.get() | {(org_id, v) for v in virtual_record_ids})
    try:
        yield
    finally:
        _GUARDED.reset(token)


def _leases() -> RecordLeases | None:
    from app.modules.transformers.vectorstore import VectorStore

    leases = VectorStore.vrid_leases
    return leases if leases is not None and leases.bound else None


def _busy(message: str) -> Exception:
    from app.modules.transformers.vectorstore import VirtualRecordBusy

    return VirtualRecordBusy(message)


def _local_lock(org_id: str, virtual_record_id: str) -> asyncio.Lock:
    global _warned_local  # noqa: PLW0603 - one warning per process
    if not _warned_local:
        _warned_local = True
        logger.warning("VRID guard is process-local: no lease manager is bound, so other processes are not excluded")
    key = (id(asyncio.get_running_loop()), org_id, virtual_record_id)
    lock = _local_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _local_locks[key] = lock
    return lock


def hold_budget_s() -> float:
    """How long one destructive call under a guard may take: half a term, so a call that hangs cannot outlive the lease."""
    return max(1.0, messaging_env.concurrency_lease_seconds / 2)


async def bounded(call: Awaitable[_T]) -> _T:
    return await asyncio.wait_for(call, timeout=hold_budget_s())


@contextlib.asynccontextmanager
async def guard_virtual_record(
    owner: str, org_id: str | None, virtual_record_id: str | None, *, wait_s: float | None = None
) -> AsyncIterator[LeaseHandle | None]:
    """Hold the virtual record's lease for the body (``None`` when this task holds it already, or no lease manager is bound).

    Waits at most ``wait_s`` (the record lease wait by default), and not at all while this task guards another virtual record.
    A lease still held then is a ``VirtualRecordBusy``, and so is one lost while the body ran."""
    if not virtual_record_id:
        yield None
        return
    if not org_id:
        raise ValueError(f"no organisation to guard virtual record {virtual_record_id} under")
    if is_guarded(org_id, virtual_record_id):
        yield None
        return
    wait = messaging_env.record_lease_wait_seconds if wait_s is None else wait_s
    if _GUARDED.get():
        wait = 0.0
    leases = _leases()
    if leases is None:
        lock = _local_lock(org_id, virtual_record_id)
        if lock.locked() and wait <= 0:
            raise _busy(f"the virtual record {virtual_record_id} is guarded by another task")
        try:
            async with asyncio.timeout(wait if wait > 0 else None):
                await lock.acquire()
        except TimeoutError as e:
            raise _busy(f"the virtual record {virtual_record_id} stayed guarded for {wait:.0f}s") from e
        try:
            with guarded_scope(org_id, [virtual_record_id]):
                yield None
        finally:
            lock.release()
        return
    from app.modules.transformers import vectorstore

    try:
        async with leases.hold(
            lease_key(org_id, virtual_record_id), owner=owner, wait_s=wait, still_current=_always_current
        ) as handle:
            held_token = vectorstore._HELD_LEASE.set(handle)
            try:
                with guarded_scope(org_id, [virtual_record_id]):
                    yield handle
            finally:
                vectorstore._HELD_LEASE.reset(held_token)
    except RecordBusy as e:
        raise _busy(f"the virtual record {virtual_record_id} is held by another task: {e}") from e


class GuardedBatch:
    """The virtual records of a ``guard_virtual_records`` this task holds, and the ones another owner held when it asked."""

    def __init__(self, org_id: str, held: list[str], busy: list[str], leases: HeldLeases | None, keys: dict[str, str]) -> None:
        self.org_id = org_id
        self.held = held
        self.busy = busy
        self._leases = leases
        self._keys = keys

    async def confirm(self) -> list[str]:
        """Compare-and-renew every held lease, right before a destructive step: the virtual records still this task's. One
        that is not leaves ``held`` for good (its mapping row stays for the orphan sweep)."""
        if self._leases is None:
            return list(self.held)
        mine = [v for v in self.held if v in self._keys]
        kept = set(await self._leases.confirm([self._keys[v] for v in mine]))
        lost = [v for v in mine if self._keys[v] not in kept]
        if lost:
            logger.warning("vrid_guard.lost: %d virtual record lease(s) lapsed before a delete; skipped: %s", len(lost), lost[:20])
            self.held = [v for v in self.held if v not in lost]
        return list(self.held)


@contextlib.asynccontextmanager
async def guard_virtual_records(owner: str, org_id: str | None, virtual_record_ids: Sequence[str]) -> AsyncIterator[GuardedBatch]:
    """Take the guard of every free virtual record of ``virtual_record_ids`` at once, without waiting for a held one.

    The ones this task already guards count as held (the outer guard confirms them). A lease store error raises before the body."""
    ids = list(dict.fromkeys(v for v in virtual_record_ids if v))
    if not ids:
        yield GuardedBatch(org_id or "", [], [], None, {})
        return
    if not org_id:
        raise ValueError("no organisation to guard virtual records under")
    nested = [v for v in ids if is_guarded(org_id, v)]
    wanted = [v for v in ids if v not in nested]
    if not wanted:
        yield GuardedBatch(org_id, nested, [], None, {})
        return
    leases = _leases()
    if leases is None:
        taken: list[asyncio.Lock] = []
        held: list[str] = []
        busy: list[str] = []
        try:
            for vrid in sorted(wanted):
                lock = _local_lock(org_id, vrid)
                if lock.locked():
                    busy.append(vrid)
                    continue
                await lock.acquire()
                taken.append(lock)
                held.append(vrid)
            with guarded_scope(org_id, held):
                yield GuardedBatch(org_id, nested + held, busy, None, {})
        finally:
            for lock in taken:
                lock.release()
        return
    keys = {v: lease_key(org_id, v) for v in wanted}
    async with leases.hold_many(list(keys.values()), owner=owner) as many:
        held = [v for v in wanted if keys[v] in many.held]
        busy = [v for v in wanted if keys[v] not in many.held]
        with guarded_scope(org_id, held):
            yield GuardedBatch(org_id, nested + held, busy, many, {v: keys[v] for v in held})


async def _always_current() -> bool:
    return True


__all__ = [
    "GuardedBatch",
    "bounded",
    "guard_virtual_record",
    "guard_virtual_records",
    "guarded_scope",
    "hold_budget_s",
    "is_guarded",
    "lease_key",
]
