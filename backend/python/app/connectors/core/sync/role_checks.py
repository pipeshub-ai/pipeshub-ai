"""Starts the check which person roles a connector's records carry before anyone asks a question that needs it
(``docs/record-query.md``, "Role carriers").

"Which tickets have no assignee" is decided only once the connector is checked: until then a ticket with no assignee
edge may be one the source keeps no assignee for. A question starts the check too, but the first one on each connector
would then be answered with nothing.

It starts when a sync ends, and a pass every few minutes covers what no sync end reaches: collections and sources that
applications push to, connectors that do not sync any more or were synced by a version before this one, and a check
that failed. A connector is checked once: after that the writers keep its set exact, and the pass reads only the list
of an organization's connectors.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app.core.org_context import for_org, spawn_detached
from app.core.org_jobs import for_each_org
from app.modules.retrieval.record_query.role_carriers import (
    known_role_carriers,
    queue_backfill,
    room_in_queue,
    stop_role_carrier_backfills,
)
from app.services.graph_db.common.utils import role_carriers_known
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

CHECK_INTERVAL_S = 300.0
# After an update no connector is checked yet: the pass keeps so many under way, and queues the next when one is done.
# They take turns, one page of one connector at a time, so a small one does not wait for a large one to end.
MAX_UNDER_WAY = 10
_JOB = "role_checks"

# Strong refs: the loop holds only weak ones.
_started: set[asyncio.Task[None]] = set()


def check_roles_after_sync(graph_provider: IGraphDBProvider, org_id: str | None, connector_id: str) -> None:
    """Queues the connector's check unless it is checked already. Work of its own, so the run that ended does not wait."""
    if not org_id:
        return

    async def check() -> None:
        with for_org(org_id, job=_JOB):
            await known_role_carriers(graph_provider, org_id, [connector_id])

    task = spawn_detached(check(), name=_JOB)
    _started.add(task)
    task.add_done_callback(_started.discard)


async def stop_role_checks() -> None:
    """Ends the checks that ended syncs started, and what they queued: the service's shutdown, once no sync can end any
    more. What is left is checked after the next start."""
    here = asyncio.get_running_loop()
    ending = {task for task in _started if task.get_loop() is here}
    for task in ending:
        task.cancel()
    if ending:
        await asyncio.wait(ending, timeout=10)
    await stop_role_carrier_backfills()


async def check_unchecked_connectors(graph_provider: IGraphDBProvider, logger: logging.Logger) -> dict[str, Exception]:
    """Queues the check of every connector and collection not checked yet, organization by organization. Returns the
    organizations whose connectors could not be listed; their failure is the caller's to log."""
    unread: dict[str, Exception] = {}
    if not graph_provider.serves("backfill_role_carriers"):
        return unread

    async def check_org(org_id: str) -> None:
        try:
            # Paused ones too: their records are still found.
            apps = await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True)
        except Exception as e:
            unread[org_id] = e
            return
        for app in apps:
            app_id = app.get("_key") or app.get("id")
            if app_id and not role_carriers_known(app):
                await room_in_queue(MAX_UNDER_WAY)
                queue_backfill(graph_provider, org_id, str(app_id))

    await for_each_org(graph_provider, _JOB, check_org, logger, raise_on_error=True)
    return unread


async def check_unchecked_connectors_forever(graph_provider: IGraphDBProvider, logger: logging.Logger) -> None:
    """A pass every ``CHECK_INTERVAL_S``. Every connectors process may run it: only one at a time pages a connector."""
    failing = False
    while True:
        await asyncio.sleep(CHECK_INTERVAL_S)
        error: Exception | None = None
        try:
            unread = await check_unchecked_connectors(graph_provider, logger)
            error = next(iter(unread.values()), None)
        except Exception as e:
            error = e
        # One line for an outage, however many passes it lasts.
        if error is not None and not failing:
            log_failure(logger, "role_checks.failed", error, level=logging.WARNING, include_error_text=False)
        failing = error is not None


__all__ = ["check_roles_after_sync", "check_unchecked_connectors", "check_unchecked_connectors_forever", "stop_role_checks"]
