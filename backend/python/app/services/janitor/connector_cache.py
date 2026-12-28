"""``connectorCacheOrphans``: the git cache of a connector that was deleted, on every host that has one.

GitHub Teams and GitLab keep repositories in a local cache, and its cleaner runs as part of their syncs. After the last
such connector is deleted, or on a host none of them syncs on any more, nothing else would remove the source code. A
directory in use by a running git process is left for the next run, and one of a connector that exists is never touched.

The cache root is a setting, so it may hold other people's files too. Only a folder named like a connector is ever taken
for one that is gone.
"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.content_cache.owner import HeartbeatWatcher
from app.connectors.core.base.content_cache.sweeper import Sweeper
from app.connectors.core.base.content_cache.tombstone import (
    default_cache_root,
    default_scratch_root,
)
from app.services.janitor.task import BatchResult
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.services.janitor.task import JanitorContext


_CONNECTOR_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")  # as the connector registry makes them


class ConnectorCacheOrphansTask:
    name = "connectorCacheOrphans"
    interval_seconds = 3600.0
    leased = False  # the cache is this host's, or a volume whose other users are told by their owner files
    default_enabled = True
    default_dry_run = False
    setting_keys: tuple[str, ...] = ()

    def __init__(self) -> None:
        # Kept between runs: another host's owner is dead only once its counter stood still from one run to the next.
        self._watcher = HeartbeatWatcher()

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        graph = ctx.graph_provider
        if graph is None:
            raise RuntimeError("the graph provider is not ready")

        async def status(_org: str, connector: str) -> str | None:
            if not _CONNECTOR_ID.fullmatch(connector):
                return "NOT_A_CONNECTOR"
            app = await graph.get_document(connector, CollectionNames.APPS.value, raise_on_error=True)
            return None if app is None else app.get("status") or "ACTIVE"

        report = await Sweeper(default_cache_root(), scratch=default_scratch_root(), watcher=self._watcher).remove_gone(
            time.time(), status, dry_run=ctx.dry_run,
        )
        skipped = report.skipped_unknown + report.retry_later
        if report.removed or skipped:
            log_event(ctx.logger, "janitor.connector_cache.swept", removed=len(report.removed), in_use_or_busy=report.retry_later,
                      unreadable=report.skipped_unknown, dry_run=ctx.dry_run)
        return BatchResult(processed=len(report.removed) + skipped, deleted=len(report.removed), skipped=skipped)


__all__ = ["ConnectorCacheOrphansTask"]
