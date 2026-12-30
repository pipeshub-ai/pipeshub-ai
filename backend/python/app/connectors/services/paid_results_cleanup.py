"""Stored model outputs (paid results) of a connector's or knowledge base's records, removed with its delete.

A record delete purges its own paid results (``deleteRecord``), but a connector or knowledge base delete removes its
records in the graph and sends connector-scoped events that name no record, and the storage release does not cover
``paid-results/``. So the ids are read before the graph delete and recorded with it
(``conversation_redaction_intents``): settling that entry purges them, whatever ``PAID_CACHE_WRITE`` says (results stored
before it was switched off go too), and an id not purged stays in the entry for the janitor. The same ids name the
records whose text the org's conversations must lose.

The same listing removes each record's replay set from Redis (``replay_set.forget_records``), which the graph delete
does not reach either. It runs before the graph delete, since nothing can list the records after it; a delete that
stops before the graph delete lists them again when it is redelivered or finished by the storage-release reconciler.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING

from app import platform_events
from app.modules.indexing import replay_set
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.paid_cache import access as paid_cache_access
from app.services.paid_cache.cache import DeleteMarkersNotSet
from app.services.paid_cache.store import PURGE_BATCH_MAX
from app.services.vector_db.rebuild_state import redis_from_config_service
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import Sequence
    from logging import Logger

    from redis.asyncio import Redis

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

PAGE_SIZE = 1000
# The longest one purge of a delete, or of one entry the janitor settles, holds its caller.
PURGE_SECONDS = 60.0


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


async def purge_paid_results(
    config_service: ConfigurationService, org_id: str, record_ids: Sequence[str], *, until: float | None = None,
) -> list[str]:
    """Purge the records' paid-result folders and answer the ids still to purge. Never raises: one org's storage must not
    stop its caller. Ends at ``until`` (loop time; ``PURGE_SECONDS`` from now without it), and at the first batch the
    storage refused as a whole (it is down). A batch purged without its delete markers is not done, but the next one goes on."""
    left = dict.fromkeys(record_ids)
    ids = list(left)
    failure: BaseException | None = None
    try:
        async with asyncio.timeout_at(asyncio.get_running_loop().time() + PURGE_SECONDS if until is None else until):
            cache = paid_cache_access.paid_cache_for(config_service, logger)
            for i in range(0, len(ids), PURGE_BATCH_MAX):
                chunk = ids[i:i + PURGE_BATCH_MAX]
                outcomes = await cache.delete_records(org_id, chunk)
                for r in chunk:
                    if outcomes.get(r) is None:
                        del left[r]
                errors = [error for error in outcomes.values() if error is not None]
                failure = errors[0] if errors else failure
                if len([e for e in errors if not isinstance(e, DeleteMarkersNotSet)]) == len(chunk):
                    break
    except Exception as exc:
        failure = exc
    if left:
        error_class.log_failure(
            logger, "paid_results.purge_left", failure or RuntimeError("not purged"), level=logging.WARNING, include_error_text=False,
            records=len(left),
        )
    return list(left)
