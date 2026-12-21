"""Remove record history documents whose record is gone, at least once a day.

A delete takes a record's history with it (``app/services/graph_db/record_history.py``), and connector and org purges remove what is
left as their last step. This sweep is for what can still be left: on ArangoDB, a delete that committed and then failed or crashed before
its second history pass; on any store, records erased by a release whose purge did not name the histories. A missing org or connector
document is never a reason to remove a history: a history removed by mistake cannot be captured again once its source has expired the
events. It lists the orgs from the history documents themselves, so an org that no longer exists is still visited. It expects to remove
nothing: any count is logged as ``history.orphans``. One replica leads, through a Redis lease of its own.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from app.connectors.core.sync.sync_coordinator import leader_owner_identity
from app.core.org_context import for_org, system
from app.modules.attributes.history import HISTORY_SWEEP_INTERVAL_S
from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)
from app.services.graph_db.record_history import PURGE_PAGE
from app.services.messaging.utils import MessagingUtils
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.modules.indexing.vector_membership_backfill import LeaderLock
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

JOB = "history_sweep"
LEADER_KEY = "history_sweep:leader"
STARTUP_GRACE_SECONDS = 600.0
LEASE_TTL_SECONDS = 60 * 60
ORG_PAGE = 500
# A tick removes at most this many pages per org; what is left goes on the next tick.
MAX_PAGES_PER_ORG = 20


async def history_orgs(graph: IGraphDBProvider) -> list[str]:
    """Every org that holds a history document, read under ``system(JOB)``; a failed read raises."""
    out: list[str] = []
    after = ""
    with system(JOB):
        while True:
            page = await graph.list_history_orgs(after=after, limit=ORG_PAGE)
            out.extend(page)
            if len(page) < ORG_PAGE:
                return out
            after = page[-1]


class HistorySweeper:
    def __init__(self, *, logger: Logger, graph_provider: IGraphDBProvider, lock: LeaderLock) -> None:
        self.logger = logger
        self.graph = graph_provider
        self.lock = lock

    async def tick(self) -> dict[str, int]:
        """``orgs`` visited, ``orphans`` removed and ``failed`` orgs; ``{"not_leader": 1}`` when another replica leads."""
        if not await self.lock.try_acquire():
            return {"not_leader": 1}
        started = time.monotonic()
        out = {"orgs": 0, "orphans": 0, "failed": 0}
        try:
            for org_id in await history_orgs(self.graph):
                out["orgs"] += 1
                with for_org(org_id, job=JOB):
                    try:
                        removed = await self._sweep_org(org_id)
                    except Exception as e:
                        # one org's failure leaves its documents for the next tick; the others are still swept
                        out["failed"] += 1
                        error_class.log_failure(self.logger, "history.sweep.org_failed", e, include_error_text=False)
                        continue
                    if removed:
                        out["orphans"] += removed
                        log_event(self.logger, "history.orphans", level=logging.WARNING, orphans=removed)
        finally:
            await self.lock.release()
        log_event(self.logger, "history.sweep.end", orgs=out["orgs"], orphans=out["orphans"], failed=out["failed"],
                  ms=int((time.monotonic() - started) * 1000))
        return out

    async def _sweep_org(self, org_id: str) -> int:
        removed = 0
        for _ in range(MAX_PAGES_PER_ORG):
            n = await self.graph.sweep_record_histories(org_id, limit=PURGE_PAGE)
            removed += n
            if n < PURGE_PAGE:
                break
        return removed


async def run_history_sweep_loop(
    app_container: Any,  # noqa: ANN401
    graph_provider: IGraphDBProvider,
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    logger = app_container.logger()
    await sleep(STARTUP_GRACE_SECONDS)
    owner = f"history-sweep:{leader_owner_identity()}"
    lock: VectorMembershipBackfillLeaderLock | None = None
    try:
        while True:
            try:
                if lock is None:
                    lock = VectorMembershipBackfillLeaderLock(
                        logger, await MessagingUtils._get_redis_config(app_container), owner,
                        ttl_seconds=LEASE_TTL_SECONDS, key=LEADER_KEY,
                    )
                await HistorySweeper(logger=logger, graph_provider=graph_provider, lock=lock).tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                error_class.log_failure(logger, "history.sweep.tick_failed", e, include_error_text=False)
                if lock is not None:
                    await lock.close()
                    lock = None
            await sleep(HISTORY_SWEEP_INTERVAL_S)
    finally:
        if lock is not None:
            await lock.release()
            await lock.close()
