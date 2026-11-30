"""Which person roles each connector's record types carry (``docs/record-query.md``).

The recall check treats a search hit with no edge of the asked role as a
possible match, since the graph may have missed it. That is only true of a
record type that ever carries the role: a mail has no assignee. Each
connector node holds the ``RECORD_TYPE:EDGE_TYPE`` pairs its records carry,
written beside the edges; a connector whose set is not known to be exact yet
is queued for its backfill here, and its hits stay possible meanwhile.

The backfill is background work, never part of the query that found the
connector pending: one worker per process pages through the queued
connectors in turn, one bounded page at a time with a pause between pages,
outside any request's deadline. The graph keeps the cursor, so a backfill
stopped by a restart or a failure resumes where it stopped.
"""

from __future__ import annotations

import asyncio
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
# A connector whose page failed is not queued again before this, however many queries meet it.
RETRY_AFTER_SECONDS = 300.0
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
    graph: IGraphDBProvider, org_id: str, app_ids: Iterable[str],
) -> dict[str, frozenset[str]]:
    """The exact pairs of each connector in ``app_ids`` that has them; one
    left out decides nothing. Never raises: a failed read decides nothing."""
    wanted = sorted({a for a in app_ids if a})
    if not wanted:
        return {}
    try:
        stored = await graph.get_role_carriers(org_id, wanted)
    except Exception as exc:  # NotImplementedInPostgres too: every hit stays possible
        logger.info("role carriers: not read (%s) apps=%d", type(exc).__name__, len(wanted))
        return {}
    for app_id, pairs in stored.items():
        if pairs is None:
            _queue_backfill(graph, org_id, app_id)
    return {app_id: pairs for app_id, pairs in stored.items() if pairs is not None}


def _queue_backfill(graph: IGraphDBProvider, org_id: str, app_id: str) -> None:
    work = _backfills
    key = (org_id, app_id)
    now = time.monotonic()
    if key in work.queue or work.retry_at.get(key, 0.0) > now:
        return
    for stale in [k for k, at in work.retry_at.items() if at <= now]:
        del work.retry_at[stale]
    work.queue[key] = graph
    logger.debug("role carriers: backfill queued app=%s queued=%d", app_id, len(work.queue))
    if work.worker is None or work.worker.done():
        work.worker = spawn_detached(_drain(work), name="role-carriers")


async def _drain(work: _Backfills) -> None:
    pacer = LoopShare(max_pause_seconds=_MAX_LOOP_PAUSE_SECONDS)
    while work.queue:
        (org_id, app_id), graph = next(iter(work.queue.items()))
        del work.queue[(org_id, app_id)]
        pacer.begin()
        try:
            with for_org(org_id, job="role_carriers"):
                done = await graph.backfill_role_carriers(org_id, app_id, limit=PAGE_SIZE)
        except Exception as exc:  # the cursor is kept: a later query queues it again and it resumes there
            work.retry_at[(org_id, app_id)] = time.monotonic() + RETRY_AFTER_SECONDS
            # A query may have queued it again while the page ran; that copy would skip the wait.
            work.queue.pop((org_id, app_id), None)
            logger.warning("role carriers: backfill page failed app=%s (%s)", app_id, type(exc).__name__)
        else:
            if done:
                logger.info("role carriers: backfilled app=%s", app_id)
            else:
                work.queue.setdefault((org_id, app_id), graph)
                logger.debug("role carriers: backfill page done app=%s", app_id)
        await pacer.pause()
        await asyncio.sleep(PAGE_PAUSE_SECONDS)


__all__ = ["known_role_carriers"]
