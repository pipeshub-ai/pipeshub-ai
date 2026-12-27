"""Trim the graph's deletion log to ``RETENTION_S``.

Every hard delete of a record, record group or app writes a row (``app/services/graph_db/deletion_log.py``), so without a trim
the log grows with every delete for ever. One replica leads, through a Redis lease of its own (the late-write sweep's lock class), and each
tick removes, per org, the rows older than the retention, a bounded number of pages per org so one tick stays short.

Before an org's first delete the trimmer raises the org's trim horizon (``projector_state.raise_trim_horizon``): a reader
whose checkpoint is below it finds the gap and sweeps the index for documents whose record is gone, rather than keep
them for ever. A horizon that is not stored trims nothing for that org.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from app.connectors.core.sync.sync_coordinator import leader_owner_identity
from app.core.org_context import for_org
from app.core.org_jobs import all_org_ids
from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)
from app.modules.record_index.projector_state import raise_trim_horizon
from app.services.graph_db.deletion_log import RETENTION_S
from app.services.messaging.utils import MessagingUtils
from app.utils import error_class
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.modules.indexing.vector_membership_backfill import LeaderLock
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

JOB = "deletion_log_trim"
LEADER_KEY = "deletion_log_trim:leader"
TICK_SECONDS = 60 * 60.0
STARTUP_GRACE_SECONDS = 300.0
LEASE_TTL_SECONDS = 30 * 60
PAGE = 5_000
# A tick removes at most this many pages per org; what is left goes on the next tick.
MAX_PAGES_PER_ORG = 20


class DeletionLogTrimmer:
    def __init__(self, *, logger: Logger, graph_provider: IGraphDBProvider, lock: LeaderLock,
                 config: ConfigurationService, now_ms: Callable[[], int] = get_epoch_timestamp_in_ms) -> None:
        self.logger = logger
        self.graph = graph_provider
        self.lock = lock
        self.config = config
        self.now_ms = now_ms

    async def tick(self) -> dict[str, int]:
        """``orgs`` walked, ``removed`` rows and ``failed`` orgs; ``{"not_leader": 1}`` when another replica leads."""
        if not await self.lock.try_acquire():
            return {"not_leader": 1}
        started = time.monotonic()
        cutoff = self.now_ms() - RETENTION_S * 1000
        out = {"orgs": 0, "removed": 0, "failed": 0}
        try:
            for org_id in await all_org_ids(self.graph, JOB):
                out["orgs"] += 1
                with for_org(org_id, job=JOB):
                    try:
                        await self._trim_org(org_id, cutoff, out)
                    except Exception as e:
                        # one org's failure leaves its rows for the next tick; the others are still trimmed (the org id is the context's)
                        out["failed"] += 1
                        error_class.log_failure(self.logger, "deletion_log.trim.org_failed", e, include_error_text=False)
        finally:
            await self.lock.release()
        log_event(self.logger, "deletion_log.trim.end", orgs=out["orgs"], removed=out["removed"], failed=out["failed"],
                  ms=int((time.monotonic() - started) * 1000))
        return out

    async def _trim_org(self, org_id: str, cutoff: int, out: dict[str, int]) -> None:
        await raise_trim_horizon(self.config, org_id, cutoff)
        # Counted per page: each page commits on its own, so a later page's failure does not undo the earlier ones.
        for _ in range(MAX_PAGES_PER_ORG):
            n = await self.graph.trim_deletion_log(org_id, before_ms=cutoff, limit=PAGE)
            out["removed"] += n
            if n < PAGE:
                break


async def run_deletion_log_trim_loop(
    app_container: Any,  # noqa: ANN401
    graph_provider: IGraphDBProvider,
    *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    logger = app_container.logger()
    await sleep(STARTUP_GRACE_SECONDS)
    owner = f"deletion-log-trim:{leader_owner_identity()}"
    lock: VectorMembershipBackfillLeaderLock | None = None
    try:
        while True:
            try:
                if lock is None:
                    lock = VectorMembershipBackfillLeaderLock(
                        logger, await MessagingUtils._get_redis_config(app_container), owner,
                        ttl_seconds=LEASE_TTL_SECONDS, key=LEADER_KEY,
                    )
                await DeletionLogTrimmer(logger=logger, graph_provider=graph_provider, lock=lock,
                                         config=app_container.config_service()).tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                error_class.log_failure(logger, "deletion_log.trim.tick_failed", e, include_error_text=False)
                if lock is not None:
                    await lock.close()
                    lock = None
            await sleep(TICK_SECONDS)
    finally:
        if lock is not None:
            await lock.release()
            await lock.close()
