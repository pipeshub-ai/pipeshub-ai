"""The exclusivity lease a record's processing holds, taken by stages that write what it writes.

The record consumer holds ``record:<recordId>`` for the whole of a record's indexing, the stored
record's write included. A stage that read-modify-writes the stored record takes the same lease,
so a re-index of new content cannot land between its read and its write.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextvars import ContextVar
from uuid import uuid4

from app.core.org_context import spawn_in_request
from app.services.distributed.interface import IDistributedLeaseManager
from app.services.messaging.config import messaging_env

_POLL_S = 1.0
# Shortest renewal interval for a held lease (a third of its term otherwise).
_MIN_RENEW_S = 1.0
# A confirm whose lease store errors is asked once more, after this pause.
_CONFIRM_TRIES = 2
_CONFIRM_RETRY_PAUSE_S = 0.2


# The records whose lease the running task already holds, with the task that holds each: the record consumer's, for the length of
# its handler. A write the handler makes through ``RecordLeases.hold`` for such a record runs under that lease; waiting for it would
# be waiting for itself (the attach's inline settle did, for the follower deadline: 300 s). The map travels into the tasks this task
# starts, but each entry names its owner and is honoured only in that task: a child task, which may outlive the event, still waits.
_HELD_RECORDS: ContextVar["dict[str, asyncio.Task[object] | None]"] = ContextVar("held_record_leases", default={})


def holds_record_lease(record_id: str) -> bool:
    """Whether the current task is the one that holds ``record_id``'s lease (see ``holding_record_lease``)."""
    held = _HELD_RECORDS.get()
    if record_id not in held:
        return False
    try:
        current = asyncio.current_task()
    except RuntimeError:
        current = None
    return held[record_id] is current


@contextlib.contextmanager
def holding_record_lease(record_id: str) -> "Iterator[None]":
    """Mark ``record_id``'s lease as held by the current task, until the body ends."""
    try:
        owner = asyncio.current_task()
    except RuntimeError:
        owner = None
    token = _HELD_RECORDS.set({**_HELD_RECORDS.get(), record_id: owner})
    try:
        yield
    finally:
        _HELD_RECORDS.reset(token)


async def run_holding_record_lease[T](record_id: str | None, body: "Callable[[], Awaitable[T]]") -> T:
    """Run ``body`` in the current task as the holder of ``record_id``'s lease (no scope when ``record_id`` is None).

    The consumers start their handler in a task of its own, so this is its entry point: the scope belongs to that task."""
    if record_id is None:
        return await body()
    with holding_record_lease(record_id):
        return await body()


class RevisionSuperseded(Exception):
    """The record moved to a newer revision: this job's output must not be written."""


class RecordBusy(Exception):
    """The record's lease stayed held for longer than the job could wait."""


class LeaseLost(RecordBusy):
    """The held lease could not be renewed: a re-index may own the record now, so the holder
    stopped before its next write. A ``RecordBusy``, so the job is retried."""


class LeaseHandle:
    """What a ``hold`` gives its body: a way to confirm, right before a destructive write, that the lease is still this holder's."""

    def __init__(self, manager: IDistributedLeaseManager | None, pool: str, holder: str, lease_s: float) -> None:
        self._manager, self._pool, self._holder, self._lease_s = manager, pool, holder, lease_s

    async def confirm(self) -> bool:
        """Compare-and-renew on the holder's own token: True only when the manager still has this holder as the owner (and the term is
        extended, so the write that follows is not overtaken while it takes less than a term). An answer of "not ours" is final. A
        store that errors is asked once more after a short pause, so one blip does not hand the delivery back; a second error counts
        as not ours."""
        if self._manager is None:
            return True
        for attempt in range(_CONFIRM_TRIES):
            try:
                return bool(await self._manager.renew(self._pool, self._holder, self._lease_s))
            except Exception:
                if attempt + 1 < _CONFIRM_TRIES:
                    await asyncio.sleep(_CONFIRM_RETRY_PAUSE_S)
        return False


class RecordLeases:
    """Bound when the consumers start, which is when the lease manager exists. Unbound (no
    distributed concurrency), holding only re-checks the revision."""

    def __init__(self) -> None:
        super().__init__()
        self._manager: IDistributedLeaseManager | None = None

    @property
    def bound(self) -> bool:
        return self._manager is not None

    def bind(self, manager: IDistributedLeaseManager | None) -> None:
        self._manager = manager

    async def claim(self, record_id: str) -> str | None:
        """Take ``record_id``'s lease if nobody holds it, for a short check-and-write.

        Returns the holder to give to ``release``, or ``None`` when a live holder has it or there is no lease
        manager to ask. The lease is not renewed: do not keep it for long.
        """
        manager = self._manager
        if manager is None:
            return None
        holder = f"claim:{uuid4().hex[:8]}"
        if await manager.try_acquire(f"record:{record_id}", holder, 1, messaging_env.concurrency_lease_seconds):
            return holder
        return None

    async def release(self, record_id: str, holder: str) -> None:
        manager = self._manager
        if manager is not None:
            with contextlib.suppress(Exception):
                await manager.release(f"record:{record_id}", holder)

    @contextlib.asynccontextmanager
    async def hold(
        self,
        record_id: str,
        *,
        owner: str,
        wait_s: float,
        still_current: Callable[[], Awaitable[bool]],
    ) -> AsyncIterator[LeaseHandle]:
        """Hold ``record_id``'s lease, with the record still on the job's revision. The body gets a ``LeaseHandle``.

        Raises ``RevisionSuperseded`` as soon as it is not (a re-index started while this waited),
        and ``RecordBusy`` when the lease stays held for ``wait_s``. When the held lease is lost
        (``LeaseLost``), the task that entered the hold is cancelled at its next await, so the
        body writes nothing more.
        """
        manager = self._manager
        if manager is None or holds_record_lease(record_id):
            # No lease store, or this task already holds the record's lease (its consumer does, for the whole event): the
            # revision is still checked, and nothing waits for a lease that only this task could release.
            if not await still_current():
                raise RevisionSuperseded(record_id)
            yield LeaseHandle(None, "", "", 0.0)
            return
        pool, holder = f"record:{record_id}", f"{owner}:{uuid4().hex[:8]}"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, wait_s)
        while not await manager.try_acquire(pool, holder, 1, messaging_env.concurrency_lease_seconds):
            if not await still_current():
                raise RevisionSuperseded(record_id)
            if loop.time() >= deadline:
                raise RecordBusy(f"record {record_id} stayed busy for {wait_s:.0f}s")
            await asyncio.sleep(_POLL_S)
        # Held across a record's enrichment writes (graph, vectors), which can outlast one lease
        # term: renew it so a re-index cannot take the record while those writes are landing.
        lease_s = messaging_env.concurrency_lease_seconds
        task = asyncio.current_task()
        lost: list[str] = []
        holding = True
        cancel_sent = False

        def on_lost(reason: str) -> None:
            nonlocal cancel_sent
            # Only while the body may still write: past it, the cleanup below must not be cut short.
            if holding and not lost and task is not None:
                lost.append(reason)
                cancel_sent = True
                _ = task.cancel()

        def absorb_own_cancel() -> bool:
            # Called only where a CancelledError was just delivered: it was ours when on_lost sent
            # one and no other cancellation is still counted (uncancel leaves those in place).
            nonlocal cancel_sent
            if not cancel_sent or task is None:
                return False
            cancel_sent = False
            return task.uncancel() == 0

        renewer = asyncio.create_task(_keep_renewed(manager, pool, holder, lease_s, on_lost))
        try:
            if not await still_current():
                raise RevisionSuperseded(record_id)
            yield LeaseHandle(manager, pool, holder, lease_s)
        except asyncio.CancelledError:
            if not absorb_own_cancel():
                raise
        finally:
            holding = False
            _ = renewer.cancel()
            try:
                # A loss noticed as the body returned may not have been delivered yet: take it here,
                # at a suspension point that is certain, rather than in the release below.
                _ = await asyncio.wait({renewer})
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                if not absorb_own_cancel():
                    raise
            with contextlib.suppress(Exception):
                await manager.release(pool, holder)
        # Writes may have landed after the lease lapsed, however the body ended: retry the job.
        if lost:
            if cancel_sent and task is not None:
                # The body swallowed the cancellation and ran on: take back the request it consumed.
                _ = task.uncancel()
            raise LeaseLost(f"record {record_id}: {lost[0]}")

    @contextlib.asynccontextmanager
    async def hold_many(self, keys: Sequence[str], *, owner: str) -> AsyncIterator["HeldLeases"]:
        """Take every free lease of ``keys`` at once, never waiting for a held one. The body gets the keys it holds and the
        ones another owner held. One task renews them all; each is released on exit (its term covers a crash).

        A lease store that errors raises before the body runs, with whatever was taken released: the caller must not go
        on as if it held them. Unbound, every key counts as held."""
        manager = self._manager
        wanted = list(dict.fromkeys(k for k in keys if k))
        if manager is None:
            yield HeldLeases(None, dict.fromkeys(wanted, ""), [], 0.0)
            return
        lease_s = messaging_env.concurrency_lease_seconds
        holders = {k: f"{owner}:{uuid4().hex[:8]}" for k in wanted}
        gate = asyncio.Semaphore(_HOLD_MANY_IN_FLIGHT)

        async def take(key: str) -> bool:
            async with gate:
                return bool(await manager.try_acquire(f"record:{key}", holders[key], 1, lease_s))

        results = await asyncio.gather(*(take(k) for k in wanted), return_exceptions=True)
        taken = {k: holders[k] for k, ok in zip(wanted, results) if ok is True}
        error = next((r for r in results if isinstance(r, BaseException)), None)
        held = HeldLeases(manager, taken, [k for k, ok in zip(wanted, results) if ok is False], lease_s)
        if error is not None:
            await held.release_all()
            raise error
        # The caller's own work: its context (its org) is the renewer's.
        renewer = spawn_in_request(held.keep_renewed()) if taken else None
        try:
            yield held
        finally:
            if renewer is not None:
                _ = renewer.cancel()
                _ = await asyncio.gather(renewer, return_exceptions=True)
            await held.release_all()


_HOLD_MANY_IN_FLIGHT = 16


class HeldLeases:
    """The leases a ``hold_many`` took (key to holder token), and the keys it found held by another owner."""

    def __init__(self, manager: IDistributedLeaseManager | None, held: dict[str, str], busy: list[str], lease_s: float) -> None:
        self._manager, self._lease_s = manager, lease_s
        self.held = dict(held)
        self.busy = list(busy)

    def _drop(self, keys: Sequence[str]) -> None:
        for key in keys:
            _ = self.held.pop(key, None)

    async def confirm(self, keys: Sequence[str]) -> list[str]:
        """Compare-and-renew each of ``keys`` on its own token: the ones still this holder's. A key that is not (or a store
        that errors twice) is dropped for good, so nothing more is done under it."""
        mine = [k for k in keys if k in self.held]
        if self._manager is None or not mine:
            return mine
        pairs = [(f"record:{k}", self.held[k]) for k in mine]
        answer: dict[tuple[str, str], bool] | None = None
        for attempt in range(_CONFIRM_TRIES):
            try:
                answer = await self._manager.renew_many(pairs, self._lease_s)
                break
            except Exception:
                if attempt + 1 < _CONFIRM_TRIES:
                    await asyncio.sleep(_CONFIRM_RETRY_PAUSE_S)
        lost = [k for k, pair in zip(mine, pairs) if not (answer or {}).get(pair)]
        self._drop(lost)
        return [k for k in mine if k not in lost]

    async def keep_renewed(self) -> None:
        """Renew every held lease each third of the term; a lease the store no longer gives this holder is dropped, and all
        of them are once renewals have failed for nearly a term."""
        if self._manager is None:
            return
        interval = max(_MIN_RENEW_S, self._lease_s / 3)
        deadline = max(interval, self._lease_s - interval)
        loop = asyncio.get_running_loop()
        last_success = loop.time()
        while self.held:
            await asyncio.sleep(interval)
            pairs = {(f"record:{k}", h): k for k, h in self.held.items()}
            try:
                answer = await self._manager.renew_many(list(pairs), self._lease_s)
            except Exception:
                if loop.time() - last_success >= deadline:
                    self._drop(list(self.held))
                continue
            self._drop([k for pair, k in pairs.items() if not answer.get(pair)])
            last_success = loop.time()

    async def release_all(self) -> None:
        if self._manager is None:
            return
        for key, holder in list(self.held.items()):
            with contextlib.suppress(Exception):
                await self._manager.release(f"record:{key}", holder)
        self.held.clear()


async def _keep_renewed(
    manager: IDistributedLeaseManager, pool: str, holder: str, lease_s: float, on_lost: Callable[[str], None]
) -> None:
    """Renew every third of the term; lost when the manager says this holder no longer has the
    lease, or when renewals keep failing until one interval before the term ends (the same rule
    as ``LeaseRenewer``)."""
    interval = max(_MIN_RENEW_S, lease_s / 3)
    deadline = max(interval, lease_s - interval)
    loop = asyncio.get_running_loop()
    last_success = loop.time()
    while True:
        await asyncio.sleep(interval)
        try:
            renewed = await manager.renew(pool, holder, lease_s)
        except Exception as exc:
            if loop.time() - last_success >= deadline:
                on_lost(f"lease renewals kept failing ({exc!r})")
                return
            continue
        if not renewed:
            on_lost("the lease is no longer held")
            return
        last_success = loop.time()
