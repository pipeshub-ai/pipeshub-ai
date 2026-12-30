"""Clear the priority of the Linear tickets stored with ``UNKNOWN`` for Linear's "No priority".

Linear's priority 0 means the issue has no priority. The connector stored it as ``UNKNOWN``; it now stores no value
(``app/connectors/sources/linear/priority.py``), as every other source does, so the record query counts the ticket under
``priority missing: true``. A store holding both forms would make ``missing: true`` and ``in [UNKNOWN]`` silently partial,
so this rewrite ships with that change. The connector reached ``UNKNOWN`` only through priority 0, so every Linear ticket
holding it is a "No priority" ticket.

Run once, beside the service, which does not wait for it. Each Linear connector's tickets are walked in key order, a page
at a time with a pause between pages, and each page is one conditional write: a ticket still holding ``UNKNOWN`` loses
it, any other value a sync wrote meanwhile is left as written. So a rerun after a partial run is harmless. The stored
ticket does not say which connector version wrote it, so an ``UNKNOWN`` the new connector writes for a number Linear does
not document (it documents 0 to 4), while the run walks that connector, is cleared too, until that issue is read again.

An app stored without an ``orgId`` (an older app whose ownership backfill has not run yet) is rewritten under the one org
that links it. One that no org, or several, link is nobody's: no org lists, syncs or reads it, so it is left as it is.
Any failed read or write (an outage), the link read included, ends the run without the done mark, and the next start
runs it again.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, RecordTypes
from app.core.org_context import for_org, org_of, system
from app.models.entities import Priority
from app.services.graph_db.common.utils import org_id_from_app_edge
from app.services.graph_db.conditions import EQ, Cond
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MIGRATION_FLAG_KEY = "/migrations/linear_no_priority_v1"
PAGE = 500
# Between pages, so a large Linear install does not hold the store's write capacity while syncs run.
PAUSE_SECONDS = 0.2
_APPS_PAGE = 200
_JOB = "linear_no_priority"
_STILL_UNKNOWN = (Cond("priority", EQ, Priority.UNKNOWN.value),)


def _is_linear(app: dict[str, Any]) -> bool:
    return str(app.get("type") or "").replace(" ", "").lower() == "linear"


async def _linear_apps(graph_provider: IGraphDBProvider) -> list[dict[str, Any]]:
    apps: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        with system(_JOB):
            page = await graph_provider.get_documents_paginated(
                CollectionNames.APPS.value, limit=_APPS_PAGE, sort_field="_key", after_key=after, raise_on_error=True,
            )
        apps.extend(a for a in page or [] if _is_linear(a))
        if not page or len(page) < _APPS_PAGE:
            return apps
        after = page[-1].get("_key") or page[-1].get("id")
        if not after:
            return apps


async def _rewrite_connector(graph_provider: IGraphDBProvider, connector_id: str) -> int:
    """Clear ``UNKNOWN`` on the connector's tickets; the number cleared. Raises on any failed read or write."""
    cleared = 0
    after: str | None = None
    while True:
        # (connectorId, recordType) in this order: Neo4j walks it by its (connectorId, id) index.
        page = await graph_provider.get_documents_paginated(
            CollectionNames.RECORDS.value, limit=PAGE, sort_field="_key", after_key=after, raise_on_error=True,
            filters={"connectorId": connector_id, "recordType": RecordTypes.TICKET.value}, return_fields=["_key"],
        )
        keys = [str(k) for d in page or [] if (k := d.get("_key") or d.get("id"))]
        if keys:
            written = await graph_provider.update_nodes_if(
                CollectionNames.TICKETS.value, {k: {"priority": None} for k in keys}, _STILL_UNKNOWN,
            )
            cleared += len(written)
        if not page or len(page) < PAGE or not keys:
            return cleared
        after = keys[-1]
        await asyncio.sleep(PAUSE_SECONDS)


async def run_linear_no_priority_rewrite(
    graph_provider: IGraphDBProvider, config_service: ConfigurationService, logger: Logger,
) -> dict[str, Any]:
    """The rewrite, once: ``{"success", "cleared", ...}``. Marked done only when every Linear connector was walked whole."""
    try:
        flag = await config_service.get_config(MIGRATION_FLAG_KEY, use_cache=False, raise_on_error=True)
    except Exception as e:
        # Not knowing whether it ran is no reason to skip it: it is idempotent.
        error_class.log_failure(logger, "migration.linear_no_priority.flag_unread", e, include_error_text=False)
        flag = None
    if isinstance(flag, dict) and flag.get("done") is True:
        return {"success": True, "cleared": 0, "skipped": True}

    logger.info("migration.linear_no_priority.start")
    try:
        apps = await _linear_apps(graph_provider)
    except Exception as e:
        error_class.log_failure(logger, "migration.linear_no_priority.failed", e, include_error_text=False)
        return {"success": False, "cleared": 0, "error": "apps_unread"}

    cleared, failed, unowned = 0, 0, 0
    for app in apps:
        connector_id = app.get("_key") or app.get("id")
        if not connector_id:
            continue
        try:
            org_id = org_of(app)
            if not org_id:
                with system(_JOB):
                    org_id = await org_id_from_app_edge(graph_provider, str(connector_id), raise_on_error=True)
            if not org_id:
                unowned += 1
                logger.warning("migration.linear_no_priority.connector_unowned", extra={"connector_id": connector_id})
                continue
            with for_org(str(org_id), job=_JOB):
                done = await _rewrite_connector(graph_provider, str(connector_id))
            cleared += done
            logger.info("migration.linear_no_priority.connector_done", extra={"connector_id": connector_id, "count": done})
        except Exception as e:
            failed += 1
            error_class.log_failure(logger, "migration.linear_no_priority.failed", e, include_error_text=False,
                                    connector_id=connector_id)
    if failed:
        return {"success": False, "cleared": cleared, "error": "connectors_failed", "failed": failed}

    try:
        written = await config_service.set_config(
            MIGRATION_FLAG_KEY, {"done": True, "cleared": cleared, "timestamp": get_epoch_timestamp_in_ms()},
            raise_on_error=True,
        )
    except Exception as e:
        # Left pending: the next start walks again and clears nothing.
        error_class.log_failure(logger, "migration.linear_no_priority.flag_unwritten", e, include_error_text=False)
        return {"success": False, "cleared": cleared, "error": "flag_unwritten"}
    if not written:
        # Some stores answer a failed write with False rather than an error.
        logger.error("migration.linear_no_priority.flag_unwritten")
        return {"success": False, "cleared": cleared, "error": "flag_unwritten"}
    logger.info("migration.linear_no_priority.end", extra={"count": cleared, "connectors": len(apps), "unowned": unowned})
    return {"success": True, "cleared": cleared, **({"unowned": unowned} if unowned else {})}


async def run_linear_no_priority_rewrite_at_startup(
    graph_provider: IGraphDBProvider, config_service: ConfigurationService, logger: Logger,
) -> None:
    """The start-up call, a task of its own."""
    try:
        await run_linear_no_priority_rewrite(graph_provider, config_service, logger)
    except Exception as e:
        error_class.log_failure(logger, "migration.linear_no_priority.failed", e, include_error_text=False)
