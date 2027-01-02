"""Erasing one deleted org from everything this service reaches, once its grace window is over.

Node selects the org (deleted, past the window) and publishes ``orgPurged``; ``purge_org`` runs one bounded pass and
answers ``done``, ``busy`` (run again later), ``refused``, ``failed`` or ``dryRun``. Every step selects only what is
left, so a pass that stopped part way resumes on the next one, and the graph goes last: it is how a retry finds the
rest. Node removes its own documents, files and keys only after a ``done``.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.configuration_service import NO_CHANGE, delete_config_or_raise
from app.config.constants.arangodb import CollectionNames, Connectors, ProgressStatus
from app.connectors.core.base.version_time import drop_version_time_demand
from app.connectors.services import late_write_sweep, storage_release
from app.connectors.services.connector_intents import ConnectorIntentStore
from app.connectors.sources.custom_source import removal as source_removals
from app.connectors.sources.custom_source.model import is_custom_source
from app.connectors.sources.local_repo import store as local_repo_store
from app.core.org_context import org_of
from app.modules.indexing.deleted_org import settle_deleted_org_records
from app.services.graph_db.common.utils import NOBODYS_ORG, held_by_another_org
from app.services.principal_lifecycle.org_state import org_node_erasable
from app.services.principal_lifecycle.purge_results import org_purge_requested
from app.services.vector_db.collection_epoch import (
    EPOCH_DIRECTORY,
    sweep_window_seconds,
)
from app.services.vector_db.collection_pin import PIN_DIRECTORY
from app.services.vector_db.org_delete import count_org_vectors, delete_org_vectors
from app.utils.env_config import env_seconds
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
    storage_release.UNCONFIRMED_DIRECTORY,
    late_write_sweep.PENDING_DIRECTORY,
    source_removals.PENDING_DIRECTORY,  # settled just before, by ``remove_org_sources``
)
# How long a pass waits for the org's records to leave the indexing queue before it erases them anyway: a record stuck
# QUEUED or IN_PROGRESS (its event lost, its worker gone) would otherwise hold the erase forever.
DEFAULT_INDEXING_WAIT_SECONDS = 6 * 3600.0
INDEXING_WAIT_PREFIX = "/services/janitor/orgPurge/indexingWait/"
# How long the erase holds the vector delete once it first finds the org erasable while a record-index projector may be
# writing: a projector page checks the org right before each write, so only a write it had already sent can land, and
# that write ends within the store's page write deadline (``PROJECTOR_PAGE_WRITE_DEADLINE_S``), well inside this.
ORG_PURGE_PROJECTOR_QUIESCE_S = 180
PROJECTOR_QUIESCE_PREFIX = "/services/janitor/orgPurge/projectorQuiesce/"
# Stuck records named in the result and the log.
_STUCK_SAMPLE = 20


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
    # Whether a knowledge base's files are gone; None while storage still deletes them.
    release_storage: Callable[[str], Awaitable[bool | None]]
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


def _no_run_is_stale(_record: dict[str, Any]) -> bool:
    """A record in progress may have a live run: the bounded wait decides about it, not this pass."""
    return False


def indexing_wait_key(org_id: str) -> str:
    return f"{INDEXING_WAIT_PREFIX}{org_id}"


async def _stuck_records(graph: IGraphDBProvider, org_id: str) -> list[str]:
    keys: list[str] = []
    for status in (ProgressStatus.QUEUED.value, ProgressStatus.IN_PROGRESS.value):
        rows = await graph.get_documents_paginated(
            CollectionNames.RECORDS.value, limit=_STUCK_SAMPLE, filters={"orgId": org_id, "indexingStatus": status},
            return_fields=["_key"], raise_on_error=True,
        )
        keys += [str(k) for r in rows or [] if (k := r.get("_key") or r.get("id"))]
    return keys[:_STUCK_SAMPLE]


async def _indexing_gate(deps: OrgPurgeDeps, org_id: str, now: int) -> dict[str, Any] | None:
    """None when the pass may go on; otherwise its ``busy`` answer.

    The first pass that finds the org's records in the indexing queue notes when; one that still finds them
    ``ORG_PURGE_INDEXING_WAIT_SECONDS`` later goes on and names what it found (``indexingSkipped``). Once the graph
    has none of the org's records, an event still queued for one finds it gone and is dropped; only a run already past
    that read can still write, so ``_settle`` holds the ``done`` back for as long as such a run can last.

    A QUEUED record has no run, so it is marked not indexed here and does not hold the erase: the indexing service's
    recovery does the same for a deleted org, but only for one whose node it lists."""
    if not await _indexing_in_flight(deps.graph, org_id):
        return None
    try:
        settled = await settle_deleted_org_records(deps.graph, org_id, _no_run_is_stale, deps.logger)
    except Exception as e:
        # The bounded wait below still ends it.
        deps.logger.warning("Org purge of %s could not mark its queued records not indexed: %s: %s", org_id, type(e).__name__, e)
        settled = 0
    if settled and not await _indexing_in_flight(deps.graph, org_id):
        return None
    key = indexing_wait_key(org_id)
    state = await deps.config_service.get_config(key, use_cache=False)
    state = state if isinstance(state, dict) else {}
    since = state.get("since")
    if not isinstance(since, (int, float)):
        await deps.config_service.update_config(key, lambda _current: {"since": now}, keep_in_cache=False)
        return {"state": "busy", "at": now, "reason": "indexing", "waitingSince": now}
    wait_ms = env_seconds("ORG_PURGE_INDEXING_WAIT_SECONDS", DEFAULT_INDEXING_WAIT_SECONDS) * 1000
    if now - since < wait_ms:
        return {"state": "busy", "at": now, "reason": "indexing", "waitingSince": since}
    stuck = await _stuck_records(deps.graph, org_id)
    deps.logger.warning(
        "Org purge of %s goes on after waiting %ds for its records to leave the indexing queue; still queued or in progress: %s",
        org_id, int((now - since) / 1000), stuck,
    )
    if not state.get("skipped"):
        await deps.config_service.update_config(key, lambda _current: {"since": since, "skipped": stuck}, keep_in_cache=False)
    return None


async def _settle(deps: OrgPurgeDeps, org_id: str, now: int) -> dict[str, Any] | None:
    """After a pass that went on past records still being indexed: ``busy`` until a run that had read one of them before
    the graph lost it can no longer write (``sweep_window_seconds``), so the residual check sees any late points."""
    key = indexing_wait_key(org_id)
    state = await deps.config_service.get_config(key, use_cache=False)
    if not isinstance(state, dict) or not state.get("skipped"):
        return None
    if not isinstance(state.get("settleFrom"), (int, float)):
        stored: dict[str, Any] | None = None

        def mark(current: Any) -> Any:  # noqa: ANN401
            # Computed from the record as stored: another pass may have erased it or started the settle meanwhile.
            nonlocal stored
            stored = current if isinstance(current, dict) and current.get("skipped") else None
            if stored is None or isinstance(stored.get("settleFrom"), (int, float)):
                return NO_CHANGE
            stored = {**stored, "settleFrom": now}
            return stored

        await deps.config_service.update_config(key, mark, keep_in_cache=False)
        if stored is None:
            return None
        state = stored
    settle_from = state["settleFrom"]
    if now - settle_from < sweep_window_seconds() * 1000:
        return {"state": "busy", "at": now, "reason": "indexingSettle", "indexingSkipped": state["skipped"]}
    return None


def projector_quiesce_key(org_id: str) -> str:
    return f"{PROJECTOR_QUIESCE_PREFIX}{org_id}"


def _projector_serves(deps: OrgPurgeDeps) -> bool:
    """Whether a record-index projector can be writing this install's index: both its switches on and a writer that
    serves readers. Off, nothing writes the index outside a request, and the erase does not wait."""
    from app.modules.record_index.projector import (
        switched_on,  # deferred: the projector imports widely
    )

    if not switched_on():
        return False
    getter = getattr(deps.vector_db, "record_index_writer", None)
    writer = getter() if callable(getter) else None
    return writer is not None and bool(writer.capabilities().serves_readers)


async def _projector_quiesce(deps: OrgPurgeDeps, org_id: str, now: int) -> dict[str, Any] | None:
    """``busy`` for ``ORG_PURGE_PROJECTOR_QUIESCE_S`` from the first pass that reaches the vector delete, while a projector
    serves readers; None when the pass may go on. A repeated residual check cannot replace it: a write in flight can
    land after any check."""
    if not _projector_serves(deps):
        return None
    key = projector_quiesce_key(org_id)
    state = await deps.config_service.get_config(key, use_cache=False, raise_on_error=True)
    since = state.get("since") if isinstance(state, dict) else None
    if not isinstance(since, (int, float)):
        started = now

        def start(current: Any) -> Any:  # noqa: ANN401
            # Another pass may have started the wait since the read; restarting it would hold the erase past the quiesce.
            nonlocal started
            stored = current.get("since") if isinstance(current, dict) else None
            if isinstance(stored, (int, float)):
                started = stored
                return NO_CHANGE
            return {"since": now}

        await deps.config_service.update_config(key, start, keep_in_cache=False)
        since = started
    if now - since < ORG_PURGE_PROJECTOR_QUIESCE_S * 1000:
        return {"state": "busy", "at": now, "reason": "projector", "waitingSince": since}
    return None


async def _apps(
    graph: IGraphDBProvider, org_id: str, *, has_org_node: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    # Without the org node its app edges are gone too; the apps still carry the org id.
    apps = (
        await graph.get_org_apps(org_id, active_only=False, raise_on_error=True) if has_org_node
        else await graph.get_nodes_by_filters(CollectionNames.APPS.value, {"orgId": org_id}, raise_on_error=True)
    )
    # One that names no org and that another org links too is not this org's to erase.
    apps = [a for a in apps if not await held_by_another_org(graph, _id(a), a, org_id)]
    kb = Connectors.KNOWLEDGE_BASE.value
    return [a for a in apps if a.get("type") != kb], [a for a in apps if a.get("type") == kb]


async def _stamp_org(graph: IGraphDBProvider, org_id: str, apps: list[dict[str, Any]]) -> None:
    """Write the org on its apps that name none, before anything of them goes: a delete that stops part way may have removed
    the link, and the next pass then still finds the app, and what names only the app, by the org it names."""
    for app in apps:
        if not org_of(app) and not await graph.update_node(_id(app), CollectionNames.APPS.value, {"orgId": org_id}):
            raise RuntimeError(f"connector {_id(app)} could not be marked as the org's")


async def _leave_to_nobody(graph: IGraphDBProvider, org_id: str, log: Logger) -> None:
    """Mark each app that names no org and that another org links too as nobody's, before this org's link goes with it:
    linked by the other org alone, it would become that org's."""
    links = await graph.get_edges_from_node(
        f"{CollectionNames.ORGS.value}/{org_id}", CollectionNames.ORG_APP_RELATION.value, raise_on_error=True,
    )
    for app_id in {str(link.get("to_id") or link.get("_to")).rsplit("/", 1)[-1] for link in links or []}:
        app = await graph.get_document(app_id, CollectionNames.APPS.value, raise_on_error=True)
        if not app or org_of(app) or not await held_by_another_org(graph, app_id, app, org_id):
            continue
        if not await graph.update_node(app_id, CollectionNames.APPS.value, {"orgId": NOBODYS_ORG}):
            raise RuntimeError(f"connector {app_id} could not be left to nobody")
        log.warning("Connector %s is left to nobody: its owner is not certain", app_id)


async def _counts(deps: OrgPurgeDeps, org_id: str) -> dict[str, int]:
    return {
        "graph": await deps.graph.count_org_nodes(org_id),
        "vector": await count_org_vectors(org_id, deps.registry, deps.vector_db, deps.entity_store),
    }


async def _delete_kbs(deps: OrgPurgeDeps, org_id: str, kbs: list[dict[str, Any]], now: int) -> dict[str, Any] | None:
    """None when the pass may go on; ``busy`` while storage still deletes the files of one, which is no failure."""
    for kb in kbs:
        kb_id = _id(kb)
        if not kb_id:
            continue
        if await deps.kb_service._mark_deleting(kb_id) is not None:
            deleted = await deps.kb_service.finish_delete(org_id, kb_id)
            if not deleted.get("success"):
                raise RuntimeError(f"knowledge base {kb_id} not deleted: {deleted.get('reason')}")
        released = await deps.release_storage(kb_id)
        if released is None:
            return {"state": "busy", "at": now, "reason": "storage"}
        if not released:
            raise RuntimeError(f"storage of knowledge base {kb_id} not released")
    return None


def org_keyed_directories() -> tuple[str, ...]:
    """Directories in which the key ``<directory><org>``, and every key under ``<directory><org>/``, belongs to that
    org alone. A test checks that every key this service writes named by an org is under one of them or is removed by
    another step of the erase. Not the session ends (Node writes them) nor which connection each person last used
    (``connection_guard.USED_DIRECTORY``, which this service may not delete): the Node API's org erase removes both."""
    # Deferred: these modules import widely.
    from app.agents.agent_tool_confirmation import CONFIRMATIONS_PREFIX
    from app.connectors.services.conversation_redaction_intents import (
        DIRECTORY as REDACTION_INTENTS,
    )
    from app.connectors.services.flat_storage_migration import PROGRESS_DIRECTORY
    from app.connectors.services.owed_files import NOTICE_DIRECTORY, OWED_DIRECTORY
    from app.connectors.sources.custom_source.attributes import (
        LOCK_DIRECTORY as SCHEMA_LOCKS,
    )
    from app.harness.credentials.vault import VAULT_ROOT
    from app.modules.attributes.catalog_store import V2_ROOT as ATTRIBUTE_CATALOG_ROOT
    from app.modules.attributes.coverage import COVERAGE_ROOT
    from app.modules.coding_sessions.service import SESSIONS_DIRECTORY
    from app.modules.demo_data.access import DEMO_DATA_DIRECTORY
    from app.modules.indexing.points_repair import STATE_DIRECTORY
    from app.modules.memory_index.watermarks import WATERMARK_DIRECTORY
    from app.modules.record_index.projector_state import PROJECTOR_ROOT
    from app.modules.record_index.stores import CATALOG_ROOT, CHECKPOINT_ROOT
    from app.services.principal_lifecycle.user_handover import HANDOVER_DIRECTORY

    return (STATE_DIRECTORY, PROGRESS_DIRECTORY, DEMO_DATA_DIRECTORY, f"{VAULT_ROOT}/", HANDOVER_DIRECTORY,
            f"{CATALOG_ROOT}/", f"{CHECKPOINT_ROOT}/", REDACTION_INTENTS, WATERMARK_DIRECTORY, f"{ATTRIBUTE_CATALOG_ROOT}/",
            f"{COVERAGE_ROOT}/", f"{PROJECTOR_ROOT}/", f"{CONFIRMATIONS_PREFIX}/", SCHEMA_LOCKS,
            OWED_DIRECTORY, NOTICE_DIRECTORY, SESSIONS_DIRECTORY)


async def delete_org_global_keys(config_service: ConfigurationService, org_id: str) -> None:
    """Keys outside the org's own prefix that are named by it: those of ``org_keyed_directories`` (points repair and
    storage migration state, demo data choices, harness credentials, the record index's attribute catalog
    and backfill checkpoints, the record index projector's watermarks, the conversation redaction intents of deleted connectors,
    the memory index's projection watermarks,
    the attribute catalog and coverage, the tool confirmations of the org's agents, the stored files still to be removed), and the epoch state and precision pins of the
    org's collections and its pins in shared collections (``<collection>/<org>``). Org ids are unique tokens, so a
    collection whose name carries the id is the org's."""
    for directory in org_keyed_directories():
        # Checked: a delete the store failed raises, so the pass fails and is retried instead of answering done.
        await delete_config_or_raise(config_service, f"{directory}{org_id}")
        # A listed key is deleted as listed: a store may list it under a namespace of its own.
        for key in await config_service.list_keys_in_directory(f"{directory}{org_id}/"):
            await delete_config_or_raise(config_service, key)
    base = f"{EPOCH_DIRECTORY}/"
    for key in await config_service.list_keys_in_directory(base):
        if key.startswith(base) and org_id in key[len(base):].split("/", 1)[0]:
            await config_service.delete_config(key)
    base = f"{PIN_DIRECTORY}/"
    for key in await config_service.list_keys_in_directory(base):
        collection, _, org = key[len(base):].partition("/") if key.startswith(base) else ("", "", "")
        if org_id in collection or org == org_id:
            await config_service.delete_config(key)


async def _erase_projector_state(config_service: ConfigurationService, org_id: str) -> None:
    """Again right before ``done``: a projector pass that read the org's state before the erase can save a cursor or a
    second-pass entry after ``delete_org_global_keys`` walked the directory, and no count would show it."""
    from app.modules.record_index.projector_state import (
        PROJECTOR_ROOT,  # deferred, as in org_keyed_directories
    )

    await delete_config_or_raise(config_service, f"{PROJECTOR_ROOT}/{org_id}")
    for key in await config_service.list_keys_in_directory(f"{PROJECTOR_ROOT}/{org_id}/"):
        await delete_config_or_raise(config_service, key)


async def _clear_intents(config_service: ConfigurationService, org_id: str) -> int:
    return sum([
        await ConnectorIntentStore(directory, RuntimeError, "intent").clear_for_org(config_service, org_id)
        for directory in _INTENT_DIRECTORIES
    ])


async def purge_org(
    deps: OrgPurgeDeps, org_id: str, *, dry_run: bool, connectors_in_graph: bool = False,
) -> dict[str, Any]:
    """One pass; never raises (a failure is the ``failed`` result, which Node retries).

    Refused unless the graph's org node says the org is inactive, which the org-deleted event wrote, so an org someone
    undeleted by hand is never erased. With no org node at all (an earlier pass removed it last, or it was lost) a live
    pass goes on only when Node marked the request (``org_purge_requested``). ``done`` only once nothing of the org is
    left in the graph or the vectors. ``connectors_in_graph``: skip the per-connector deletes
    (vendor clean-up, per-connector storage release) and let the graph sweep take the connectors' nodes; for an org
    whose connectors never reached a vendor worth cleaning up."""
    now = get_epoch_timestamp_in_ms()
    if not org_id:
        return {"state": "failed", "at": now, "error": "no orgId"}
    log = deps.logger
    try:
        org = await deps.graph.get_document(org_id, CollectionNames.ORGS.value, raise_on_error=True)
        if org is None:
            if not dry_run and not await org_purge_requested(deps.config_service, org_id):
                counts = await _counts(deps, org_id)
                if not any(counts.values()):
                    # A redelivered request for an org an earlier pass finished.
                    await _erase_projector_state(deps.config_service, org_id)
                    return {"state": "done", "at": now, **counts, "kv": 0}
                log.warning("Org purge refused: org %s has no graph node and Node did not ask for it", org_id)
                return {"state": "refused", "at": now, "reason": "noOrgNode", **counts}
        elif not org_node_erasable(org):
            log.warning("Org purge refused: the graph says org %s is active", org_id)
            return {"state": "refused", "at": now, "reason": "orgActive"}
        if dry_run:
            # A dry run only reads, so it reports even while records of the org are being indexed; a live pass waits.
            indexing = await _indexing_in_flight(deps.graph, org_id)
            connectors, kbs = await _apps(deps.graph, org_id, has_org_node=org is not None)
            return {
                "state": "dryRun", "at": now,
                "counts": {
                    "connectors": len(connectors), "knowledgeBases": len(kbs), **await _counts(deps, org_id),
                    "localRepoBytes": local_repo_store.org_dir_bytes(org_id, deps.local_repo_base),
                    "indexingInFlight": int(indexing),
                },
            }
        if (waiting := await _indexing_gate(deps, org_id, now)) is not None:
            return waiting
        connectors, kbs = await _apps(deps.graph, org_id, has_org_node=org is not None)
        await _stamp_org(deps.graph, org_id, [*connectors, *kbs])
        if org is not None:
            await _leave_to_nobody(deps.graph, org_id, log)
        # Before the connectors go (their ids go with them): the ids of the org's records waiting for a version-time read.
        await drop_version_time_demand([_id(a) for a in connectors])

        if not connectors_in_graph and connectors:
            for app in connectors:
                if app.get("status") != "DELETING":
                    await deps.request_connector_delete(org_id, app)
            log.info("Org purge of %s waits for %d connector delete(s)", org_id, len(connectors))
            return {"state": "busy", "at": now, "reason": "connectors", "pending": len(connectors)}

        if (waiting := await _delete_kbs(deps, org_id, kbs, now)) is not None:
            return waiting
        # Latest point it can be seen: the graph step below removes the records themselves.
        if (waiting := await _indexing_gate(deps, org_id, now)) is not None:
            return waiting

        if (waiting := await _projector_quiesce(deps, org_id, now)) is not None:
            return waiting
        # Before the graph step: it takes the rows that name the uploaded files.
        if not await source_removals.remove_org_sources(
            lambda: source_removals.source_removal(deps.graph, deps.config_service),
            deps.config_service, org_id, [_id(a) for a in connectors if is_custom_source(a)],
        ):
            return {"state": "busy", "at": now, "reason": "sourceFiles"}

        await delete_org_vectors(log, org_id, deps.registry, deps.vector_db, deps.entity_store)
        await deps.purge_paid_results(org_id)
        await asyncio.to_thread(local_repo_store.remove_org_dir, org_id, deps.local_repo_base)
        intents = await _clear_intents(deps.config_service, org_id)
        await deps.remove_org_kv(org_id)
        await delete_org_global_keys(deps.config_service, org_id)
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

        counts = await _counts(deps, org_id)
        if any(counts.values()):
            # Late writes, or nodes the sweep does not reach: Node keeps its own data and asks again.
            log.warning("Org purge of %s left %s; the next pass goes on", org_id, counts)
            return {"state": "busy", "at": now, "reason": "residual", **counts, "graphRemoved": removed}
        if (settling := await _settle(deps, org_id, now)) is not None:
            return settling
        # The graph step removed the org's deletion log rows; a delete since (a late write swept by a residual pass) wrote new
        # ones, and once the org is done nothing lists it again for the trim.
        await deps.graph.purge_deletion_log(org_id)
        await _erase_projector_state(deps.config_service, org_id)
        wait = await deps.config_service.get_config(indexing_wait_key(org_id), use_cache=False)
        result = {"state": "done", "at": now, **counts, "kv": kv_left,
                  "graphRemoved": removed, "intentsCleared": intents}
        if isinstance(wait, dict) and wait.get("skipped"):
            result["indexingSkipped"] = wait["skipped"]
        await deps.config_service.delete_config(indexing_wait_key(org_id))
        await deps.config_service.delete_config(projector_quiesce_key(org_id))
        await deps.extension.after_done(org_id)
        return result
    except Exception as e:
        log.exception("Purging org %s failed", org_id)
        return {"state": "failed", "at": now, "error": type(e).__name__}
