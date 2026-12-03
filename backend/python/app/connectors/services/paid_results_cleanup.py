"""Stored model outputs (paid results) of a connector's or knowledge base's records, removed with its delete.

A record delete purges its own paid results (``deleteRecord``), but a connector or knowledge base delete removes its
records in the graph and sends connector-scoped events that name no record, and the storage release does not cover
``paid-results/``. So the ids are read before the graph delete and purged after it. Results are only stored while
``PAID_CACHE_WRITE`` is on; with it off nothing is read. The org purge removes whatever this misses.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.paid_cache import access as paid_cache_access
from app.services.paid_cache.cache import writes_enabled

if TYPE_CHECKING:
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

PAGE_SIZE = 1000


async def connector_record_ids(graph: IGraphDBProvider, logger: Logger, org_id: str, connector_id: str) -> list[str]:
    """Every record id of the connector, trashed ones included; empty while paid-result writes are off. Never raises."""
    if not writes_enabled():
        return []
    ids: list[str] = []
    after: str | None = None
    try:
        while True:
            page = await graph.get_records_by_status(
                org_id, connector_id, None, limit=PAGE_SIZE, after_key=after, visibility=RecordVisibility.ALL,
            )
            ids.extend(r.id for r in page if getattr(r, "id", None))
            if len(page) < PAGE_SIZE:
                return ids
            after = page[-1].id
    except Exception as exc:
        logger.warning("Paid results of connector %s not listed; the org purge removes them: %s", connector_id, exc)
        return ids


async def purge_paid_results(config_service: ConfigurationService, logger: Logger, org_id: str, record_ids: list[str]) -> None:
    """Purge the records' paid-result folders. Never raises: the records are already deleted."""
    if not record_ids:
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
    if not record_ids:
        return
    left: set[str] = set()
    try:
        for i in range(0, len(record_ids), PAGE_SIZE):
            left |= await graph.get_existing_keys(CollectionNames.RECORDS.value, record_ids[i:i + PAGE_SIZE])
    except Exception as exc:
        logger.warning("Paid results of a partly deleted connector not purged; the org purge removes them: %s", exc)
        return
    await purge_paid_results(config_service, logger, org_id, [r for r in record_ids if r not in left])
