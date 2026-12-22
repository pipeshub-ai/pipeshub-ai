"""Stored model outputs (paid results) of a connector's or knowledge base's records, removed with its delete.

A record delete purges its own paid results (``deleteRecord``), but a connector or knowledge base delete removes its
records in the graph and sends connector-scoped events that name no record, and the storage release does not cover
``paid-results/``. So the ids are read before the graph delete and purged after it. Results are only stored while
``PAID_CACHE_WRITE`` is on; with it off nothing is purged. The org purge removes whatever this misses. The same ids
name the records whose text the org's conversations must lose (``conversation_redaction_intents``).

The same listing removes each record's replay set from Redis (``replay_set.forget_records``), which the graph delete
does not reach either. It runs before the graph delete, since nothing can list the records after it; a delete that
stops before the graph delete lists them again when it is redelivered or finished by the storage-release reconciler.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from app import platform_events
from app.config.constants.arangodb import CollectionNames
from app.modules.indexing import replay_set
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.paid_cache import access as paid_cache_access
from app.services.paid_cache.cache import writes_enabled
from app.services.vector_db.rebuild_state import redis_from_config_service

if TYPE_CHECKING:
    from logging import Logger

    from redis.asyncio import Redis

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

PAGE_SIZE = 1000


async def connector_record_ids(
    graph: IGraphDBProvider, config_service: ConfigurationService, logger: Logger, org_id: str, connector_id: str,
    *, raise_on_error: bool = False,
) -> list[str]:
    """Every record id of the connector, trashed ones included. Removes the listed records' replay sets on the way.
    A failed listing answers the ids read so far, or raises with ``raise_on_error``: a delete that must know every id
    (their conversation text goes with them) does not start on a partial list."""
    ids: list[str] = []
    after: str | None = None
    redis = await _replay_redis(config_service, logger)
    forgotten = 0
    try:
        while True:
            page = await graph.get_records_by_status(
                org_id, connector_id, None, limit=PAGE_SIZE, after_key=after, visibility=RecordVisibility.ALL,
            )
            page_ids = [r.id for r in page if getattr(r, "id", None)]
            ids.extend(page_ids)
            if redis is not None and page_ids:
                try:
                    forgotten += await replay_set.forget_records(redis, page_ids)
                except Exception as exc:
                    # shortcut: the rest of the keys live out their TTL; one failure stops the forgetting so an
                    # outage costs one line, not one per page.
                    platform_events.emit("indexing.replay_set.failed", operation="forget")
                    logger.warning("replay_set.forget_failed", extra={"connector_id": connector_id, "error_type": type(exc).__name__})
                    await _close(redis)
                    redis = None
            if len(page) < PAGE_SIZE:
                return ids
            after = page[-1].id
    except Exception as exc:
        # The org purge removes the stored results; the replay sets live out their TTL.
        logger.warning("connector_delete.records_not_listed", extra={"connector_id": connector_id, "error_type": type(exc).__name__})
        if raise_on_error:
            raise
        return ids
    finally:
        await _close(redis)
        logger.info("replay_set.forgotten", extra={"connector_id": connector_id, "removed_keys": forgotten})


async def _replay_redis(config_service: ConfigurationService, logger: Logger) -> Redis | None:
    try:
        return await redis_from_config_service(config_service)
    except Exception as exc:
        platform_events.emit("indexing.replay_set.failed", operation="forget")
        logger.warning("replay_set.forget_failed", extra={"error_type": type(exc).__name__})
        return None


async def _close(redis: Redis | None) -> None:
    if redis is not None:
        with contextlib.suppress(Exception):
            await redis.aclose()


async def purge_paid_results(config_service: ConfigurationService, logger: Logger, org_id: str, record_ids: list[str]) -> None:
    """Purge the records' paid-result folders. Never raises: the records are already deleted."""
    if not record_ids or not writes_enabled():
        return
    try:
        outcomes = await paid_cache_access.paid_cache_for(config_service, logger).purge_records(org_id, record_ids)
    except Exception as exc:
        logger.warning("Paid results of %d deleted record(s) not purged: %s", len(record_ids), exc)
        return
    failed = [r for r, error in outcomes.items() if error is not None]
    if failed:
        logger.warning("Paid results of %d of %d deleted record(s) not purged: %s", len(failed), len(record_ids), failed[:20])


async def purge_paid_results_of_gone(
    graph: IGraphDBProvider, config_service: ConfigurationService, logger: Logger, org_id: str, record_ids: list[str],
) -> None:
    """After a delete that stopped part way: purge the paid results of the listed records that are already gone. The
    retry lists only the records left, so these would otherwise wait for the org purge. Never raises."""
    if not record_ids or not writes_enabled():
        return
    left: set[str] = set()
    try:
        for i in range(0, len(record_ids), PAGE_SIZE):
            left |= await graph.get_existing_keys(CollectionNames.RECORDS.value, record_ids[i:i + PAGE_SIZE])
    except Exception as exc:
        logger.warning("Paid results of a partly deleted connector not purged; the org purge removes them: %s", exc)
        return
    await purge_paid_results(config_service, logger, org_id, [r for r in record_ids if r not in left])
