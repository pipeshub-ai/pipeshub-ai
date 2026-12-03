"""Give every org its departments, and link the records classified while it had none.

A PostgreSQL graph seeded no departments, so its orgs have none and no record got a ``belongsToDepartment`` edge. Every
start writes each org's departments and its links to them (``ensure_org_departments``: idempotent, a few upserts per
org). The first start that succeeds for every org also links the records already classified, from the department names
their classification kept, so their department filters work without a reindex; that relink is flagged done once.
"""
from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.core.org_jobs import for_each_org
from app.services.graph_db.departments import ensure_org_departments
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

RELINK_FLAG_KEY = "/migrations/department_relink_v1"


async def run_departments_migration(
    graph_provider: IGraphDBProvider, config_service: ConfigurationService, logger,
) -> dict[str, Any]:
    try:
        flag = await config_service.get_config(RELINK_FLAG_KEY)
        relink = not (flag and flag.get("done") is True)
    except Exception:
        relink = True  # an unread flag runs the relink again, which links nothing twice
    totals = {"created": 0, "linked": 0}
    waiting: list[str] = []    # the orgs with an edge whose classification is still running: not settled, so the relink is not done

    async def one_org(org_id: str) -> None:
        counts = {"created": 0, "linked": 0}
        relinked = False
        try:
            counts["created"] = await ensure_org_departments(graph_provider, org_id)
            if relink:
                # NotImplementedError: this store always had departments, so nothing was classified without them
                with contextlib.suppress(NotImplementedError):
                    answer = await graph_provider.relink_classified_departments(org_id)
                    counts["linked"] = int(answer.get("linked", 0))
                    relinked = True
                    if int(answer.get("pending", 0)):
                        waiting.append(org_id)
        finally:
            totals["created"] += counts["created"]
            totals["linked"] += counts["linked"]
            # The org's entity-index pass ran without these departments or links: clearing its marker runs it again. Cleared on every run
            # of a store that relinks until the relink is flagged done, so a clear that failed after the edges were written is made again
            # by a later run that links nothing; also when the relink failed after the departments were written.
            if relinked or counts["created"] or counts["linked"]:
                await graph_provider.update_node(org_id, CollectionNames.ORGS.value, {"entityIndexState": None})

    try:
        failed = await for_each_org(graph_provider, "departments_migration", one_org, logger, raise_on_error=True)
    except Exception as e:
        return {"success": False, "error": type(e).__name__}
    if failed:
        return {"success": False, "error": f"{len(failed)} org(s) failed", **totals}
    if waiting:
        # An edge the relink wrote stays marked while its record is being classified, as that classification may or may not have read it;
        # the next run settles it, once the classification has ended. Until then the relink is not flagged done.
        return {"success": False, "error": f"{len(waiting)} org(s) wait for a running classification", **totals}
    if relink:
        try:
            await config_service.set_config(RELINK_FLAG_KEY, {"done": True, "timestamp": get_epoch_timestamp_in_ms()})
        except Exception as e:
            logger.warning("Department relink flag not set (%s); the relink runs again at the next start", type(e).__name__)
    return {"success": True, **totals}
