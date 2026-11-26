"""Erasing one deleted org from everything this service reaches, once its grace window is over.

Node selects the org (deleted, past the window) and publishes ``orgPurged``; ``purge_org`` runs one bounded pass and
answers ``done``, ``busy`` (run again later), ``refused``, ``failed`` or ``dryRun``. Every step selects only what is
left, so a pass that stopped part way resumes on the next one, and the graph goes last: it is how a retry finds the
rest. Node removes its own documents, files and keys only after a ``done``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, Connectors, ProgressStatus
from app.connectors.services import late_write_sweep, storage_release
from app.connectors.services.connector_intents import ConnectorIntentStore
from app.connectors.sources.local_repo import store as local_repo_store
from app.services.vector_db.org_delete import count_org_vectors, delete_org_vectors
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

GRAPH_PAGE = 2000
# Nodes one pass removes before it answers busy; Node asks again on its next run.
GRAPH_BUDGET = 50_000
# The intents this purge settles itself (storage by the knowledge base deletes and Node's file delete, late writes by the
# graph sweep). Entity cleanups stay: the indexing service settles them, and it may hold the only entity index.
_INTENT_DIRECTORIES = (
    storage_release.PENDING_DIRECTORY,
    late_write_sweep.PENDING_DIRECTORY,
)


class OrgPurgeExtension:
    """What an edition erases for an org beyond the shared steps (``edition_services.org_purge_extension``)."""

    async def erase_kv(self, config_service: ConfigurationService, org_id: str) -> int:
        """Delete the org's own key-value entries; returns how many are left. Default: none beyond the shared steps,
        because the settings outside the per-connector and per-toolset keys are the install's."""
        return 0

    async def after_done(self, org_id: str) -> None:
        """Runs once a pass answered done."""


@dataclass
class OrgPurgeDeps:
    logger: Logger
    graph: IGraphDBProvider
    config_service: ConfigurationService
    kb_service: Any
    release_storage: Callable[[str], Awaitable[bool]]
    registry: Any
    vector_db: Any
    entity_store: Any
    purge_paid_results: Callable[[str], Awaitable[None]]
    # Starts the normal delete of one connector (``connector_delete_request.request_connector_delete``).
    request_connector_delete: Callable[[str, dict[str, Any]], Awaitable[None]]
    # Re-runs the delete-time removal of the org's toolset, MCP and API toolset entries.
    remove_org_kv: Callable[[str], Awaitable[None]]
    extension: OrgPurgeExtension = field(default_factory=OrgPurgeExtension)
    local_repo_base: Any = None


def _id(doc: dict[str, Any]) -> str:
    return str(doc.get("_key") or doc.get("id") or "")


async def _indexing_in_flight(graph: IGraphDBProvider, org_id: str) -> bool:
    for status in (ProgressStatus.QUEUED.value, ProgressStatus.IN_PROGRESS.value):
        if await graph.has_nodes_by_filters(CollectionNames.RECORDS.value, filters={"orgId": org_id, "indexingStatus": status}):
            return True
    return False


async def _apps(graph: IGraphDBProvider, org_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    apps = await graph.get_org_apps(org_id, active_only=False, raise_on_error=True)
    kb = Connectors.KNOWLEDGE_BASE.value
    return [a for a in apps if a.get("type") != kb], [a for a in apps if a.get("type") == kb]


async def _counts(deps: OrgPurgeDeps, org_id: str) -> dict[str, int]:
    return {
        "graph": await deps.graph.count_org_nodes(org_id),
        "vector": await count_org_vectors(org_id, deps.registry, deps.vector_db, deps.entity_store),
    }


async def _delete_kbs(deps: OrgPurgeDeps, org_id: str, kbs: list[dict[str, Any]]) -> None:
    for kb in kbs:
        kb_id = _id(kb)
        if not kb_id:
            continue
        if await deps.kb_service._mark_deleting(kb_id) is not None:
            deleted = await deps.kb_service.finish_delete(org_id, kb_id)
            if not deleted.get("success"):
                raise RuntimeError(f"knowledge base {kb_id} not deleted: {deleted.get('reason')}")
        if not await deps.release_storage(kb_id):
            raise RuntimeError(f"storage of knowledge base {kb_id} not released")


async def _clear_intents(config_service: ConfigurationService, org_id: str) -> int:
    return sum([
        await ConnectorIntentStore(directory, RuntimeError, "intent").clear_for_org(config_service, org_id)
        for directory in _INTENT_DIRECTORIES
    ])


async def purge_org(
    deps: OrgPurgeDeps, org_id: str, *, dry_run: bool, require_inactive: bool = True, connectors_in_graph: bool = False,
) -> dict[str, Any]:
    """One pass; never raises (a failure is the ``failed`` result, which Node retries).

    ``require_inactive``: refuse unless the graph's org node says the org is inactive, which the org-deleted event
    wrote; an org someone undeleted by hand is never erased. ``connectors_in_graph``: skip the per-connector deletes
    (vendor clean-up, per-connector storage release) and let the graph sweep take the connectors' nodes; for an org
    whose connectors never reached a vendor worth cleaning up."""
    now = get_epoch_timestamp_in_ms()
    if not org_id:
        return {"state": "failed", "at": now, "error": "no orgId"}
    log = deps.logger
    try:
        org = await deps.graph.get_document(org_id, CollectionNames.ORGS.value, raise_on_error=True)
        if org is None:
            # The org node goes last, so an earlier pass finished; a redelivered request ends here.
            return {"state": "done", "at": now, **await _counts(deps, org_id), "kv": 0}
        if require_inactive and org.get("isActive") is not False:
            log.warning("Org purge refused: the graph says org %s is active", org_id)
            return {"state": "refused", "at": now, "reason": "orgActive"}
        if await _indexing_in_flight(deps.graph, org_id):
            return {"state": "busy", "at": now, "reason": "indexing"}
        connectors, kbs = await _apps(deps.graph, org_id)
        if dry_run:
            return {
                "state": "dryRun", "at": now,
                "counts": {
                    "connectors": len(connectors), "knowledgeBases": len(kbs), **await _counts(deps, org_id),
                    "localRepoBytes": local_repo_store.org_dir_bytes(org_id, deps.local_repo_base),
                },
            }

        if not connectors_in_graph and connectors:
            for app in connectors:
                if app.get("status") != "DELETING":
                    await deps.request_connector_delete(org_id, app)
            log.info("Org purge of %s waits for %d connector delete(s)", org_id, len(connectors))
            return {"state": "busy", "at": now, "reason": "connectors", "pending": len(connectors)}

        await _delete_kbs(deps, org_id, kbs)
        # Latest point it can be seen: the graph step below removes the records themselves.
        if await _indexing_in_flight(deps.graph, org_id):
            return {"state": "busy", "at": now, "reason": "indexing"}

        await delete_org_vectors(log, org_id, deps.registry, deps.vector_db, deps.entity_store)
        await deps.purge_paid_results(org_id)
        local_repo_store.remove_org_dir(org_id, deps.local_repo_base)
        intents = await _clear_intents(deps.config_service, org_id)
        await deps.remove_org_kv(org_id)
        kv_left = await deps.extension.erase_kv(deps.config_service, org_id)

        removed = 0
        while removed < GRAPH_BUDGET:
            page = await deps.graph.delete_org_data_page(org_id, GRAPH_PAGE)
            if not page:
                break
            removed += page
        else:
            log.info("Org purge of %s removed %d graph nodes this pass; more are left", org_id, removed)
            return {"state": "busy", "at": now, "reason": "graph", "graphRemoved": removed}

        result = {"state": "done", "at": now, **await _counts(deps, org_id), "kv": kv_left,
                  "graphRemoved": removed, "intentsCleared": intents}
        await deps.extension.after_done(org_id)
        return result
    except Exception as e:
        log.exception("Purging org %s failed", org_id)
        return {"state": "failed", "at": now, "error": type(e).__name__}
