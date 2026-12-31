"""Which person roles each connector's record types carry (``docs/record-query.md``).

The recall check treats a search hit with no edge of the asked role as a
possible match, since the graph may have missed it. That is only true of a
record type that ever carries the role: a mail has no assignee. Each
connector node holds the ``RECORD_TYPE:EDGE_TYPE`` pairs its records carry,
written beside the edges; a connector whose set is not known to be exact yet
(never backfilled, or backfilled under other person-role edge types) is
queued for its backfill here, and its hits stay possible meanwhile. A query
queues the connectors it meets; the connectors service queues the others
before anyone asks (``app.connectors.core.sync.role_checks``).

The backfill is background work, never part of the query that found the
connector pending: one worker per process pages through the queued
connectors in turn, one bounded page at a time with a pause between pages,
outside any request's deadline. The graph keeps the cursor, so a backfill
stopped by a restart or a failure resumes where it stopped, and a claim on
the connector, so only one process pages it at a time.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING

from app.core.org_context import for_org, spawn_detached
from app.utils.loop_share import LoopShare

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

# Records read per page: one page is one store read that fits its timeout at any connector size.
PAGE_SIZE = 500
# Between pages, so the backfill leaves the graph to syncs, indexing and queries.
PAGE_PAUSE_SECONDS = 0.5
# A connector whose page failed is not queued again before this, however many queries meet it: twice as long after each
# further failure in a row, up to the most.
RETRY_AFTER_SECONDS = 300.0
MAX_RETRY_AFTER_SECONDS = 3600.0
# A connector another process is paging is not asked about again before this.
HELD_ELSEWHERE_RETRY_SECONDS = 30.0
_MAX_LOOP_PAUSE_SECONDS = 5.0
# Between two looks at a backfill that is waited for.
WAIT_STEP_SECONDS = 0.1


class _Backfills:
    """This process's backfill work: the queued connectors in the order they are served (one not done goes to the
    back), when a failed one may be queued again and how often in a row it failed, those another process is paging, and
    the one worker draining them."""

    def __init__(self) -> None:
        self.queue: dict[tuple[str, str], IGraphDBProvider] = {}
        self.retry_at: dict[tuple[str, str], float] = {}
        self.failures: dict[tuple[str, str], int] = {}
        self.held_elsewhere: set[tuple[str, str]] = set()
        self.paging: tuple[str, str] | None = None
        self.worker: asyncio.Task[None] | None = None


_backfills = _Backfills()


async def known_role_carriers(
    graph: IGraphDBProvider, org_id: str, app_ids: Iterable[str], *, wait_seconds: float = 0.0,
) -> dict[str, frozenset[str]]:
    """The exact pairs of each connector in ``app_ids`` that has them; one
    left out decides nothing. Never raises: a failed read decides nothing.

    ``wait_seconds``: how long to wait for the backfill of one that has none, here or in another process: most take a
    second. One whose backfill failed a short while ago is not waited for, nor is a read that outlasts the wait."""
    wanted = sorted({a for a in app_ids if a})
    if not wanted:
        return {}
    try:
        stored = await graph.get_role_carriers(org_id, wanted)
    except Exception as exc:  # every hit stays possible
        logger.info("role carriers: not read (%s) apps=%d", type(exc).__name__, len(wanted))
        return {}
    clock = asyncio.get_running_loop().time
    until = clock() + wait_seconds
    while pending := [app_id for app_id, pairs in stored.items() if pairs is None]:
        for app_id in pending:
            queue_backfill(graph, org_id, app_id)
        coming = [a for a in pending if (org_id, a) in _backfills.queue or _being_paged(org_id, a)]
        left = until - clock()
        if left <= 0 or not coming:
            break
        await asyncio.sleep(min(WAIT_STEP_SECONDS, left))
        with contextlib.suppress(Exception):  # as unknown as before
            # The last look has a step of its own, so a backfill that ended just in time is seen.
            async with asyncio.timeout(max(until - clock(), WAIT_STEP_SECONDS)):
                stored |= await graph.get_role_carriers(org_id, coming)
    return {app_id: pairs for app_id, pairs in stored.items() if pairs is not None}


def _being_paged(org_id: str, app_id: str) -> bool:
    """Whether a page of the connector is read now, by this process's worker or by another process."""
    key = (org_id, app_id)
    return key == _backfills.paging or key in _backfills.held_elsewhere


async def room_in_queue(limit: int) -> None:
    """Returns once fewer than ``limit`` connectors are queued in this process: a caller with many of them to queue leaves
    room for those a query asks about."""
    while len(_backfills.queue) >= limit:
        _ensure_worker(_backfills)
        await asyncio.sleep(PAGE_PAUSE_SECONDS)


def queue_backfill(graph: IGraphDBProvider, org_id: str, app_id: str) -> None:
    """Queues the connector's backfill, unless it failed, or another process was paging it, a short while ago."""
    work = _backfills
    key = (org_id, app_id)
    now = time.monotonic()
    if work.retry_at.get(key, 0.0) > now:
        return
    # Kept a while past its wait, with the count: a connector that fails again soon after waits longer. One not tried again
    # (deleted, say) is forgotten.
    for stale in [k for k, at in work.retry_at.items() if at + MAX_RETRY_AFTER_SECONDS <= now]:
        del work.retry_at[stale]
        work.failures.pop(stale, None)
        work.held_elsewhere.discard(stale)
    if key not in work.queue:
        work.queue[key] = graph
        logger.debug("role carriers: backfill queued app=%s queued=%d", app_id, len(work.queue))
    # Whether or not the key was already queued: a worker that died (or is bound to another loop) strands its queue.
    _ensure_worker(work)


def _ensure_worker(work: _Backfills) -> None:
    """A worker that runs on this loop, started if the last one finished, died, or belongs to another loop."""
    loop = asyncio.get_running_loop()
    worker = work.worker
    if worker is not None and not worker.done():
        worker_loop = worker.get_loop()
        if worker_loop is loop:
            return
        # Its loop is closed or elsewhere: a task is awaited only by the loop it runs on, so it is stopped there and
        # replaced here; its queued connector goes back to the queue as it stops.
        if not worker_loop.is_closed():
            with contextlib.suppress(RuntimeError):
                worker_loop.call_soon_threadsafe(worker.cancel)
    work.worker = spawn_detached(_drain(work), name="role-carriers")


async def stop_role_carrier_backfills() -> None:
    """Stops this process's worker (the app's shutdown). The queue is kept: a later query would start a worker again."""
    worker = _backfills.worker
    if worker is None or worker.done():
        return
    if worker.get_loop() is not asyncio.get_running_loop():
        with contextlib.suppress(RuntimeError):
            worker.get_loop().call_soon_threadsafe(worker.cancel)
        return
    worker.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await worker


async def _drain(work: _Backfills) -> None:
    pacer = LoopShare(max_pause_seconds=_MAX_LOOP_PAUSE_SECONDS)
    in_flight: tuple[tuple[str, str], IGraphDBProvider] | None = None
    try:
        while work.queue:
            key = next(iter(work.queue))
            graph = work.queue.pop(key)
            in_flight, work.paging = (key, graph), key
            org_id, app_id = key
            pacer.begin()
            try:
                with for_org(org_id, job="role_carriers"):
                    done = await graph.backfill_role_carriers(org_id, app_id, limit=PAGE_SIZE)
            except Exception as exc:  # the cursor is kept: a later query queues it again and it resumes there
                work.held_elsewhere.discard(key)
                failed = work.failures[key] = work.failures.get(key, 0) + 1
                wait = min(RETRY_AFTER_SECONDS * 2 ** min(failed - 1, 10), MAX_RETRY_AFTER_SECONDS)
                work.retry_at[key] = time.monotonic() + wait
                # A query may have queued it again while the page ran; that copy would skip the wait.
                work.queue.pop(key, None)
                # One line for a connector that keeps failing, not one for each try.
                logger.log(logging.WARNING if failed == 1 else logging.DEBUG,
                           "role carriers: backfill page failed app=%s (%s) failures=%d", app_id, type(exc).__name__, failed)
            else:
                if done is not None:
                    work.failures.pop(key, None)
                    work.held_elsewhere.discard(key)
                if done is None:
                    # Another process holds this connector's backfill, and pages it.
                    work.held_elsewhere.add(key)
                    work.retry_at[key] = time.monotonic() + HELD_ELSEWHERE_RETRY_SECONDS
                    work.queue.pop(key, None)
                    logger.debug("role carriers: backfill held elsewhere app=%s", app_id)
                elif done:
                    logger.info("role carriers: backfilled app=%s", app_id)
                else:
                    work.queue.setdefault(key, graph)
                    logger.debug("role carriers: backfill page done app=%s", app_id)
            in_flight = work.paging = None
            await pacer.pause()
            await asyncio.sleep(PAGE_PAUSE_SECONDS)
    finally:
        work.paging = None
        # Cancelled (or ended any other way) with a connector popped and not settled: it is still pending.
        if in_flight is not None:
            work.queue.setdefault(*in_flight)


__all__ = ["known_role_carriers", "queue_backfill", "room_in_queue", "stop_role_carrier_backfills"]
