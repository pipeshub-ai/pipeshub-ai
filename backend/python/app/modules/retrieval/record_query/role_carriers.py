"""Which person roles each connector's record types carry (``docs/record-query.md``).

The recall check treats a search hit with no edge of the asked role as a
possible match, since the graph may have missed it. That is only true of a
record type that ever carries the role: a mail has no assignee. Each
connector node holds the ``RECORD_TYPE:EDGE_TYPE`` pairs its records carry,
written beside the edges; a connector whose set is not known to be exact yet
(never backfilled, or backfilled under other person-role edge types) is
queued for its backfill here, and its hits stay possible meanwhile.

The backfill is background work: one worker per process pages through the
queued connectors in turn, one bounded page at a time with a pause between
pages, outside any request's deadline. The graph keeps the cursor, so a
backfill stopped by a restart or a failure resumes where it stopped, and a
claim on the connector, so only one process pages it at a time.

One caller does not leave it to the worker: a question whether anyone holds a
role ("which tickets have no assignee") cannot be decided without the set, and
the first one asked of a connector would answer that nothing is known. It
pages the connector itself for a few seconds (``wait_seconds``); what is left
then is the worker's.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from typing import TYPE_CHECKING

from app.core.org_context import for_org, spawn_detached
from app.utils import clock
from app.utils.loop_share import LoopShare

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

# Records read per page: one page is one store read that fits its timeout at any connector size.
PAGE_SIZE = 500
# Between pages, so the backfill leaves the graph to syncs, indexing and queries.
PAGE_PAUSE_SECONDS = 0.5
# A connector whose page failed is not queued again before this, however many queries meet it.
RETRY_AFTER_SECONDS = 300.0
# A connector another process is paging is not asked about again before this.
HELD_ELSEWHERE_RETRY_SECONDS = 30.0
# How long a question that waits looks again whether the process paging the connector is done.
_HELD_ELSEWHERE_LOOK_SECONDS = 0.25
# Of a question's wait, what is kept for reading the sets again once its own pages completed one.
_READ_AGAIN_SHARE = 0.2
_MAX_LOOP_PAUSE_SECONDS = 5.0


class _Backfills:
    """This process's backfill work: the queued connectors in the order they are served (one not done goes to the
    back), when a failed one may be queued again, and the one worker draining them."""

    def __init__(self) -> None:
        self.queue: dict[tuple[str, str], IGraphDBProvider] = {}
        self.retry_at: dict[tuple[str, str], float] = {}
        self.worker: asyncio.Task[None] | None = None


_backfills = _Backfills()


async def known_role_carriers(
    graph: IGraphDBProvider, org_id: str, app_ids: Iterable[str], *, wait_seconds: float = 0.0,
) -> dict[str, frozenset[str]]:
    """The exact pairs of each connector in ``app_ids`` that has them; one
    left out decides nothing. Never raises: a failed read decides nothing.
    ``wait_seconds``: how long the caller waits for connectors not known yet,
    paging them itself and reading what that completed; 0 leaves them to the
    worker."""
    wanted = sorted({a for a in app_ids if a})
    if not wanted:
        return {}
    until = clock.monotonic() + wait_seconds
    try:
        stored = await graph.get_role_carriers(org_id, wanted)
    except Exception as exc:  # every hit stays possible
        logger.info("role carriers: not read (%s) apps=%d", type(exc).__name__, len(wanted))
        return {}
    pending = [app_id for app_id, pairs in stored.items() if pairs is None]
    try:
        if pending and wait_seconds > 0 and await _page_now(graph, org_id, pending, until - wait_seconds * _READ_AGAIN_SHARE):
            # Not started once the wait is over.
            stored.update(await asyncio.wait_for(graph.get_role_carriers(org_id, pending), until - clock.monotonic()))
    except Exception as exc:  # those paged just now stay pending for this question
        logger.info("role carriers: not read again (%s) apps=%d", type(exc).__name__, len(pending))
    finally:
        # However the wait ended, what it left is the worker's.
        for app_id, pairs in stored.items():
            if pairs is None:
                _queue_backfill(graph, org_id, app_id)
    return {app_id: pairs for app_id, pairs in stored.items() if pairs is not None}


async def _page_now(graph: IGraphDBProvider, org_id: str, app_ids: list[str], until: float) -> bool:
    """Pages the backfill of ``app_ids`` in turn, one page each, ``until`` that time (``clock.monotonic``) at the latest, so a
    large connector never keeps a small one waiting; whether any of them is complete now. A page another process holds is
    waited for. A failed page ends that connector's turns: the worker takes it up."""
    complete, waiting = False, deque(app_ids)
    while waiting and (left := until - clock.monotonic()) > 0:
        app_id = waiting.popleft()
        try:
            # A page cut off here is read again: the cursor moves only when a page is written.
            async with asyncio.timeout(left):
                done = await graph.backfill_role_carriers(org_id, app_id, limit=PAGE_SIZE)
                if done is None:
                    await asyncio.sleep(_HELD_ELSEWHERE_LOOK_SECONDS)
                    done = (await graph.get_role_carriers(org_id, [app_id])).get(app_id) is not None
        except Exception as exc:  # TimeoutError too
            logger.info("role carriers: page of a waiting question not finished app=%s (%s)", app_id, type(exc).__name__)
            continue
        if done:
            complete = True
        else:
            waiting.append(app_id)
    return complete


def _queue_backfill(graph: IGraphDBProvider, org_id: str, app_id: str) -> None:
    work = _backfills
    key = (org_id, app_id)
    now = time.monotonic()
    if work.retry_at.get(key, 0.0) > now:
        return
    for stale in [k for k, at in work.retry_at.items() if at <= now]:
        del work.retry_at[stale]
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
            in_flight = (key, graph)
            org_id, app_id = key
            pacer.begin()
            try:
                with for_org(org_id, job="role_carriers"):
                    done = await graph.backfill_role_carriers(org_id, app_id, limit=PAGE_SIZE)
            except Exception as exc:  # the cursor is kept: a later query queues it again and it resumes there
                work.retry_at[key] = time.monotonic() + RETRY_AFTER_SECONDS
                # A query may have queued it again while the page ran; that copy would skip the wait.
                work.queue.pop(key, None)
                logger.warning("role carriers: backfill page failed app=%s (%s)", app_id, type(exc).__name__)
            else:
                if done is None:
                    # Another process holds this connector's backfill, and pages it.
                    work.retry_at[key] = time.monotonic() + HELD_ELSEWHERE_RETRY_SECONDS
                    work.queue.pop(key, None)
                    logger.debug("role carriers: backfill held elsewhere app=%s", app_id)
                elif done:
                    logger.info("role carriers: backfilled app=%s", app_id)
                else:
                    work.queue.setdefault(key, graph)
                    logger.debug("role carriers: backfill page done app=%s", app_id)
            in_flight = None
            await pacer.pause()
            await asyncio.sleep(PAGE_PAUSE_SECONDS)
    finally:
        # Cancelled (or ended any other way) with a connector popped and not settled: it is still pending.
        if in_flight is not None:
            work.queue.setdefault(*in_flight)


__all__ = ["known_role_carriers", "stop_role_carrier_backfills"]
