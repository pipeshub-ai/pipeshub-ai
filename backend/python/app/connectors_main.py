import asyncio
import functools
import gc
import itertools
import json
import logging
import os
import time
import traceback
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

import app.utils.runtime_threads  # must precede all ML library imports
from app import platform_events
from app.agents.mcp.registry import get_mcp_registry
from app.agents.registry.toolset_registry import get_toolset_registry
from app.api.middlewares.auth import require_scopes
from app.api.middlewares.body_limit import BodyLimitMiddleware
from app.api.middlewares.request_log import install_request_logging
from app.api.middlewares.service_auth import install_service_auth
from app.api.routes.api_toolsets import router as api_toolsets_router
from app.api.routes.coding_sessions import router as coding_sessions_router
from app.api.routes.entity import router as entity_router
from app.api.routes.local_repos import BodyLimit as LocalReposBodyLimit
from app.api.routes.local_repos import router as local_repos_router
from app.api.routes.mcp_servers import router as mcp_servers_router
from app.api.routes.toolsets import router as toolsets_router
from app.api.validation_errors import input_free_422
from app.config.boot_keys import boot_guard
from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import AccountType, AppStatus, CollectionNames
from app.config.constants.service import OAuthScopes, config_node_constants
from app.config.secret_unavailable_handler import (
    install as install_secret_unavailable_handlers,
)
from app.connectors.api.artifacts_router import artifacts_router
from app.connectors.api.permission_explain_router import permission_explain_router
from app.connectors.api.router import CONVERT_BUFFER_PATH, CONVERT_MAX_UPLOAD_BYTES
from app.connectors.api.user_access_router import user_access_router
from app.connectors.core.base.connector.instance_lock import connector_init_lock
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.base.token_service.startup_service import startup_service
from app.connectors.core.constants import ConnectorStateKeys, SyncRunOutcome
from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.sync.resume_claim import (
    ERROR_AFTER_SECONDS,
    ERROR_EVERY_SECONDS,
    HB_CLOCK,
    HB_SEEN_AT,
    HB_SEEN_VALUE,
    JUDGED_RUN,
    OPEN_RETRY_SECONDS,
    OWED_ALWAYS,
    ROW_GONE,
    START_AT_STORE,
    START_AT_STORE_FOR,
    START_CLOCK,
    STATUS,
    ResumeClaim,
    ResumeClaimStore,
    ResumeJob,
    RowView,
    StartOutcome,
    StoreUnavailable,
    boot_resume_health,
    coordination_now_ms,
    expect_store,
    forget_pod_clock_start,
    owe_catch_up_on_live_run,
    own_clock_only,
    pod_clock_starts,
    publish_status_metrics,
    queue_behind_run,
    resume_without_claim,
    store_clock_ready,
    store_decided,
    uncorrected_pod_clock_start,
)
from app.connectors.core.sync.sync_coordinator import (
    SYNC_RUN_POD,
    connector_processes,
    executor_identity,
    get_coordinator,
    process_identity,
    run_left_by_this_pod,
    set_coordinator,
)
from app.connectors.core.sync.sync_dispatcher import (
    SubmitResult,
    SyncSpec,
    get_dispatcher,
    set_dispatcher,
)
from app.connectors.core.sync.sync_runner import (
    STALE_SYNC_REPAIR_INTERVAL_SEC,
    SYNC_STOP_REQUESTED_FOR,
    drain_queued_syncs,
    join_cleanup_tasks,
    observe_pod_heartbeat,
    repair_stale_sync,
    resumes_interrupted_full_sync,
    run_looks_dead,
    stop_was_requested,
)
from app.connectors.core.sync.task_manager import (
    code_edge_build_task_manager,
    connector_delete_task_manager,
    reindex_task_manager,
)
from app.connectors.core.thread_pool import get_shared_connector_thread_pool
from app.connectors.services.records_snapshot import EVENT as RECORDS_SNAPSHOT_EVENT
from app.connectors.services.records_snapshot import (
    RecordsSnapshot,
    interval_seconds,
    run_records_snapshot,
)
from app.connectors.sources.custom_source.admin_router import (
    router as custom_source_admin_router,
)
from app.connectors.sources.custom_source.router import install_ingest_routes
from app.connectors.sources.localKB.api.kb_router import install_push_routes, kb_router
from app.connectors.sources.localKB.api.knowledge_hub_router import (
    get_knowledge_hub_service,
    knowledge_hub_router,
)
from app.connectors.sources.web.crawl4ai_fetcher import close_shared_fetcher
from app.containers.connector import initialize_container
from app.core.envelope import configure_from_config as configure_envelope
from app.core.org_context import for_org, spawn_detached, system
from app.core.org_jobs import for_each_org, of_org
from app.edition import check_runtime_settings
from app.edition_config import (
    check_knowledge_hub_listing,
    connector_router,
    ensure_org_context,
    entity_extension_router,
    knowledge_hub_service_factory,
    oauth_apps_router,
    sharing_router,
)
from app.edition_containers import ConnectorAppContainer
from app.edition_services import (
    build_sync_dispatcher,
    configure_app,
    create_coordinator,
    get_connector_registry_cls,
    get_data_entities_processor_cls,
    get_oauth_config_registry,
    get_startup_extra_kwargs,
    max_connector_workers,
    pre_sync_hook,
    register_extra_connectors,
    scope_org_resources,
    start_sync_reaper,
    stop_sync_reaper,
    sync_executor_enabled,
)
from app.modules.code_graph.edge_build_reconciler import reconcile_forever
from app.modules.demo_data.router import demo_data_router
from app.plugins import load_plugins
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.messaging.config import (
    get_message_broker_type,
)
from app.services.messaging.kafka.utils.utils import KafkaUtils
from app.services.messaging.messaging_factory import MessagingFactory
from app.services.messaging.utils import MessagingUtils
from app.utils import error_class
from app.utils.before_consumers import run_before_consumers
from app.utils.error_class import error_text
from app.utils.gc_startup import freeze_startup_heap
from app.utils.logger import install_log_redaction
from app.utils.logging_fields import log_event
from app.utils.loop_lag_monitor import loop_lag_monitor_from_env
from app.utils.pdf_stream_conversion import document_conversion_available
from app.utils.process_hardening import mark_process_non_dumpable
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from harness_core.logs import HarnessLog

# Stop at load on a store setting this edition does not run.
check_runtime_settings()

container = ConnectorAppContainer.init("connector_service")

async def get_initialized_container() -> ConnectorAppContainer:
    """Dependency provider for initialized container"""
    # Create container instance
    if not hasattr(get_initialized_container, "_initialized"):
        await initialize_container(container)
        # Wire the container after initialization
        container.wire(
            modules=[
                "app.core.celery_app",
                "app.connectors.api.router",
                "app.api.routes.toolsets",
                "app.connectors.sources.localKB.api.kb_router",
                "app.connectors.sources.localKB.api.knowledge_hub_router",
                "app.api.routes.entity",
                "app.core.signed_url",
            ]
        )
        setattr(get_initialized_container, "_initialized", True)
    return container


async def refresh_toolset_tokens(app_container: ConnectorAppContainer) -> bool:
    """
    Refresh OAuth tokens for all authenticated toolsets.
    Uses the dedicated toolset token refresh service.
    This function triggers an initial refresh on startup, but the service
    also runs periodic refreshes automatically.
    """
    logger = app_container.logger()
    logger.info("Triggering initial toolset token refresh...")

    try:
        toolset_refresh_service = startup_service.get_toolset_token_refresh_service()

        if not toolset_refresh_service:
            logger.warning("Toolset token refresh service not initialized, skipping toolset token refresh")
            return False

        # The toolset refresh service handles all the logic internally
        # Just trigger the refresh all tokens method
        await toolset_refresh_service._refresh_all_tokens()
        logger.info("Initial toolset token refresh completed")
        return True

    except Exception as e:
        logger.error(f"Error refreshing toolset tokens: {error_text(e)}", exc_info=True)
        return False


async def initialize_sync_coordinator(
    app_container: ConnectorAppContainer, logger: logging.Logger
) -> None:
    """Install the process's lease manager before anything can start a sync.

    Always installed, so the start path is a single unconditional `begin` with
    no window where nothing guards at all. Which implementation is installed
    comes from `edition_services.create_coordinator`; here it is the in-process
    one, exact because this build runs a single sync worker.
    """
    manager = await create_coordinator(logger, app_container.config_service())
    set_coordinator(manager)
    logger.info(
        "Sync lease manager: %s (ttl=%ss, heartbeat=%ss, instance=%s)",
        type(manager).__name__, manager.ttl_sec, manager.heartbeat_sec,
        manager.instance_id,
    )


def interrupted_run_record(doc: dict, now: int) -> dict:
    """The history fields for a run this process died during: its live snapshot becomes a failed run."""
    # Imported here: every top-level import in this module counts against its E402 baseline.
    from app.connectors.core.sync.sync_errors import SyncErrorCode
    from app.connectors.core.sync.sync_progress import (
        merged_run_history,
        parse_json_field,
    )

    snapshot = parse_json_field(doc.get(ConnectorStateKeys.SYNC_PROGRESS))
    if not snapshot or not snapshot.get("runId"):
        return {ConnectorStateKeys.SYNC_PROGRESS: None}
    error = {"code": SyncErrorCode.INTERRUPTED.value, "detail": None}
    entry = {
        **{k: snapshot.get(k) for k in ("runId", "trigger", "full", "startedAt", "counts", "approximate", "unit")},
        "finishedAt": now,
        "outcome": SyncRunOutcome.FAILED.value,
        "error": error,
    }
    return {
        ConnectorStateKeys.SYNC_PROGRESS: None,
        ConnectorStateKeys.SYNC_RUNS: merged_run_history(doc.get(ConnectorStateKeys.SYNC_RUNS), entry),
        ConnectorStateKeys.LAST_SYNC_ERROR: json.dumps({**error, "runId": entry["runId"], "at": now}),
    }


async def reset_stale_sync_state(graph_provider, logger: logging.Logger) -> set[str]:
    """Reset sync state left behind by a crash. Returns the connectors it left for a lease that looked live, for
    ``recheck_skipped_sync_state``.

    Anything holding a live lease is syncing right now on some process;
    everything else marked SYNCING/FULL_SYNCING or isLocked=True is stale.
    Without this, a crash mid-sync leaves a connector showing SYNCING forever,
    and a crash inside the full-sync prep window leaves isLocked=True, which
    409s resync/config/delete with no way back short of editing the database.

    The lease filter is what makes this safe once syncs run outside this
    process: the old premise was "single-process service, nothing can be syncing
    at boot", and an API restart under that assumption would reset every sync
    running elsewhere to IDLE — after which the start guard reads IDLE and lets a
    second one begin.

    Never touches DELETING — that doc is mid-deletion, not mid-sync.

    A stale FULL_SYNCING also gets pendingFullSync. That sync's prep deleted the
    connector's sync points before it was cut off, and what the source no longer
    has is only unlinked once a full sync runs to the end. Reset to a bare IDLE,
    the connector looked healthy and its next sync was incremental, which never
    does that cleanup. With the flag, the boot resume below runs it again in full.

    It also gets pendingResync: nothing finished that run, so the request it
    was serving is still owed, and that is what lets the boot resume restart it
    on a MANUAL connector too (see ``resumes_interrupted_full_sync``).

    Org by org: the startup task binds no org, and the graph is org-scoped on
    Postgres (an unbound read raises).
    """
    skipped: set[str] = set()
    try:
        await for_each_org(
            graph_provider, "stale_sync_reset",
            functools.partial(_reset_org_stale_sync_state, graph_provider, logger, skipped=skipped), logger,
        )
    except Exception as e:
        logger.error(f"Startup sweep for stale sync state failed: {error_text(e)}", exc_info=True)
    return skipped


def _running_here(coordinator: Any, connector_id: str) -> bool:  # noqa: ANN401
    """A sync of this connector is alive in this process: it holds the lease here, or its task is running."""
    # Cannot say: leave the row (fail closed; the next boot or the stale repair frees it).
    return _running_here_or_unknown(coordinator, connector_id) is not False


def _running_here_or_unknown(coordinator: Any, connector_id: str) -> bool | None:  # noqa: ANN401
    """``_running_here``, with None when the coordinator cannot say."""
    check = getattr(coordinator, "is_running_here", None)
    if check is None:
        return False
    try:
        return check(connector_id) is True
    except Exception:
        return None


async def _reset_org_stale_sync_state(
    graph_provider: IGraphDBProvider, logger: logging.Logger, org_id: str, *, skipped: set[str] | None = None,
) -> None:
    """One org's part of ``reset_stale_sync_state``, called under that org. Adds to ``skipped`` what it left for a live lease."""
    try:
        # Both lookups go through get_nodes_by_field_in: it is the one that
        # translates _key back to "id" on both providers (Arango stores _key,
        # so a filters-based lookup would hand back {"id": None} there).
        stuck = of_org(await graph_provider.get_nodes_by_field_in(
            CollectionNames.APPS.value,
            "status",
            [AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value],
            [*_STALE_CHECK_FIELDS, ConnectorStateKeys.SYNC_PROGRESS, ConnectorStateKeys.SYNC_RUNS],
        ), org_id)
        locked = of_org(await graph_provider.get_nodes_by_field_in(
            CollectionNames.APPS.value,
            "isLocked",
            [True],
            [*_STALE_CHECK_FIELDS, ConnectorStateKeys.SYNC_PROGRESS, ConnectorStateKeys.SYNC_RUNS],
        ), org_id)

        # A locked row whose status is running but that the status read did not return (Neo4j and Arango answer a failed read
        # with []) is a run, not a locked-only row: unlocked to IDLE it would lose the full sync it owes.
        seen = {doc.get("id") for doc in stuck}
        stuck = stuck + [doc for doc in locked if doc.get("id") not in seen and doc.get("status") in _RUNNING_STATUSES]
        stuck_keys = {doc["id"] for doc in stuck if doc.get("id")}
        full_sync_keys = {
            doc["id"]
            for doc in stuck
            if doc.get("id") and doc.get("status") == AppStatus.FULL_SYNCING.value
        }
        # A locked doc mid-deletion keeps its DELETING status; only the stuck
        # lock is released for it.
        locked_only = {
            doc["id"]: doc.get("status")
            for doc in locked
            if doc.get("id") and doc["id"] not in stuck_keys
        }
        if not stuck_keys and not locked_only:
            return

        # A run this process is running right now holds a lease here (or its task is alive), whatever the coordinator can say about other
        # processes (the local one reports no liveness): a sweep deferred behind the claim store runs after the consumers and the drain
        # have started, and must not mark their runs failed. Only that: a run this process once started that is no longer alive, and a
        # user-link pass (not a sync), leave a row that is reset like any other.
        coordinator = get_coordinator()
        here = {k for k in (stuck_keys | set(locked_only)) if _running_here(coordinator, k)}
        if here:
            logger.info("Startup sweep skipping %d connector(s) running in this process", len(here))
            stuck_keys -= here
            locked_only = {k: v for k, v in locked_only.items() if k not in here}
            stuck = [doc for doc in stuck if doc.get("id") not in here]
            if not stuck_keys and not locked_only:
                return

        # Skip anything genuinely running elsewhere.
        if coordinator is not None and not getattr(
            coordinator, "reports_liveness", True
        ):
            # peek_many answers "nothing is live", not "nothing is". That is
            # only good enough when this process is the only one that can sync;
            # otherwise this would reset a sync running elsewhere to IDLE, and the
            # start guard would then read IDLE and let a second one begin.
            if connector_processes(max_connector_workers()) > 1 or sync_executor_enabled():
                # A run this pod's earlier process started died with it: repaired now, not after the stale window, while
                # its document still shows that run (a sync that started since keeps it).
                workers, executor = max_connector_workers(), sync_executor_enabled()
                left_here = [doc for doc in stuck if doc.get("id") and run_left_by_this_pod(doc, workers=workers, sync_executor=executor)]
                if left_here:
                    now = coordination_now_ms()
                    gone = [doc["id"] for doc in left_here if await repair_stale_sync(graph_provider, doc["id"], doc, now)]
                    logger.warning("Startup sweep: marked failed the syncs this pod's previous process left running", extra={"repaired": len(gone)})
                    stuck = [doc for doc in stuck if doc not in left_here]
                # A running sync moves its heartbeat every minute; only one that has not for the whole stale window is
                # repaired, and only while its document still shows that run (a sync that started since keeps it).
                await _note_pod_heartbeats(graph_provider, logger, stuck, coordination_now_ms())
                repaired = await _repair_stale(graph_provider, logger, stuck)
                logger.warning(
                    "Startup sweep: sync leases are unavailable, so only syncs with no progress for the stale window "
                    "were repaired",
                    extra={"repaired": len(repaired), "left_running": len(stuck) - len(repaired)},
                )
                return
        if coordinator is not None:
            try:
                live = await coordinator.peek_many(stuck_keys | set(locked_only))
            except Exception as e:
                # Fail safe: a sweep that cannot tell live from stale must not
                # guess, or it clears the status of a running sync.
                logger.error(f"Startup sweep could not read sync leases: {error_text(e)}")
                return
            if live:
                logger.info(
                    f"Startup sweep skipping {len(live)} connector(s) syncing elsewhere: "
                    f"{sorted(live)}"
                )
                if skipped is not None:
                    skipped |= live
            stuck_keys -= live
            locked_only = {k: v for k, v in locked_only.items() if k not in live}
            if not stuck_keys and not locked_only:
                return

        now = coordination_now_ms()
        docs_by_key = {doc["id"]: doc for doc in (stuck or []) if doc.get("id")}
        stopped_keys = {doc["id"] for doc in stuck if doc.get("id") and stop_was_requested(doc)}
        payloads = [
            {
                **interrupted_run_record(docs_by_key.get(key) or {}, now),
                "id": key,
                "status": AppStatus.IDLE.value,
                "isLocked": False,
                "updatedAtTimestamp": now,
                # The run this process was doing when it died never finished.
                ConnectorStateKeys.LAST_SYNC_FINISHED_AT: now,
                ConnectorStateKeys.LAST_SYNC_OUTCOME: SyncRunOutcome.FAILED.value,
                # The summary there is the run before it; left next to this
                # outcome, the two read as one run.
                ConnectorStateKeys.LAST_SYNC_SUMMARY: None,
                # Every interrupted run is owed a resume, an incremental one too: with several
                # processes booting, a peer's resume marker must not hide it (see ``resume_claim``).
                # Not when a person asked to stop that very run (``stop_was_requested``).
                **({ConnectorStateKeys.PENDING_RESYNC: True} if key not in stopped_keys else {}),
                **({ConnectorStateKeys.PENDING_FULL_SYNC: True} if key in full_sync_keys else {}),
            }
            for key in stuck_keys
        ]
        for key, status in locked_only.items():
            payload = {"id": key, "isLocked": False, "updatedAtTimestamp": now}
            if status != "DELETING":
                payload["status"] = AppStatus.IDLE.value
            payloads.append(payload)

        await graph_provider.batch_upsert_nodes(payloads, CollectionNames.APPS.value)
        reset_keys = sorted(stuck_keys | set(locked_only))
        logger.warning(
            f"Startup sweep reset stale sync state on {len(reset_keys)} connector(s): {reset_keys}"
        )
        owed = sorted(stuck_keys & full_sync_keys)
        if owed:
            logger.warning(
                f"Startup sweep: full sync did not finish on {len(owed)} connector(s); "
                f"they resume in full: {owed}"
            )
    except Exception as e:
        # ERROR, not the helper's WARNING: this runs once per boot, and the org's
        # locked connectors keep answering 409 until the next one.
        logger.error(f"Startup sweep for stale sync state failed org={org_id}: {error_text(e)}", exc_info=True)


_RUNNING_STATUSES = [AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value]
_STALE_CHECK_FIELDS = [
    "id", "status", "orgId", "updatedAtTimestamp", ConnectorStateKeys.LAST_SYNC_STARTED_AT, HB_CLOCK, HB_SEEN_VALUE, HB_SEEN_AT, SYNC_RUN_POD,
    SYNC_STOP_REQUESTED_FOR,
]


#: A heartbeat note that cannot be written is logged at most once per connector in this long (the sweep and the repair run every few minutes).
_NOTE_FAILURE_LOG_EVERY_SECONDS = 300.0
_note_failure_logged_at: dict[str, float] = {}


async def _note_pod_heartbeats(graph_provider: IGraphDBProvider, logger: logging.Logger, docs: list[dict], now_ms: int) -> None:
    """A heartbeat written from a pod clock is judged by observation, on the store's clock: note it now, decide in a later pass. A note that
    cannot be written leaves a dead row undeclared (nothing else will note it), so it is logged: a WARNING per connector at most every
    ``_NOTE_FAILURE_LOG_EVERY_SECONDS``."""
    for doc in docs:
        if doc.get("id") and doc.get(HB_CLOCK) == "pod":
            try:
                await observe_pod_heartbeat(graph_provider, doc["id"], doc, now_ms)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                now = time.monotonic()
                last = _note_failure_logged_at.get(doc["id"])
                if last is None or now - last >= _NOTE_FAILURE_LOG_EVERY_SECONDS:
                    _note_failure_logged_at[doc["id"]] = now
                    error_class.log_failure(
                        logger, "resume_claim.heartbeat_note_failed", e, level=logging.WARNING, include_error_text=False, connector_id=doc["id"]
                    )


def _progress_stale(doc: dict, now_ms: int, logger: logging.Logger) -> bool:
    return run_looks_dead(doc, now_ms, logger, workers=max_connector_workers(), sync_executor=sync_executor_enabled())


async def _repair_stale(graph_provider: IGraphDBProvider, logger: logging.Logger, docs: list[dict], *, requeue: bool = False) -> list[str]:
    """Repair each running status in ``docs`` whose heartbeat has not moved for the stale window (``_progress_stale``), only
    while its document still shows that run (a sync that started since keeps it). Returns the connector ids repaired.
    ``requeue``: see ``repair_stale_sync``."""
    now = coordination_now_ms()
    return [
        doc["id"] for doc in docs
        if doc.get("id") and _progress_stale(doc, now, logger)
        and await repair_stale_sync(graph_provider, doc["id"], doc, now, requeue=requeue)
    ]


# Wake tasks the periodic repair started: held until they end, so they are not collected mid-flight.
_REPAIR_WAKES: set[asyncio.Task] = set()


async def _repair_org_stale_syncs(graph_provider: IGraphDBProvider, logger: logging.Logger, org_id: str) -> None:
    docs = of_org(await graph_provider.get_nodes_by_field_in(
        CollectionNames.APPS.value, "status", _RUNNING_STATUSES, _STALE_CHECK_FIELDS,
    ), org_id)
    now = coordination_now_ms()
    await _note_pod_heartbeats(graph_provider, logger, docs, now)
    docs = [doc for doc in docs if doc.get("id") and _progress_stale(doc, now, logger)]
    coordinator = get_coordinator()
    if docs and coordinator is not None and getattr(coordinator, "reports_liveness", True):
        # As the start-up sweep does: a run that still holds its lease is alive even with no heartbeat (one started by a
        # process on the previous version writes none), and leases that cannot be read are no reason to guess.
        try:
            live = await coordinator.peek_many({doc["id"] for doc in docs})
        except Exception as e:
            error_class.log_failure(logger, "stale_sync_repair.failed", e, level=logging.WARNING, include_error_text=False, step="read_leases")
            return
        docs = [doc for doc in docs if doc["id"] not in live]
    # Queued, not left IDLE: no boot follows this pass, and a boot that ran while the dead run still looked alive (a pod-clock
    # heartbeat is only judged dead a stale window after a reader noted it) wrote its marker and started nothing. The drain
    # re-issues only a QUEUED row, and this pass wakes it rather than wait for another sync to end.
    if repaired := await _repair_stale(graph_provider, logger, docs, requeue=True):
        logger.warning("Marked failed the syncs that made no progress for the stale window", extra={"repaired": len(repaired)})
        task = spawn_detached(_wake_queued_start(graph_provider, logger, repaired, org_id), name="stale_sync_repair_wake")
        _REPAIR_WAKES.add(task)
        task.add_done_callback(_REPAIR_WAKES.discard)


async def repair_stale_syncs(graph_provider: IGraphDBProvider, logger: logging.Logger) -> None:
    """One pass of the stale check over every org. Not before the claim store's clock is known: the repair stamps the interruption
    (finish time) that a peer's marker is compared with, and the pod's clock would decide it."""
    if not store_clock_ready():
        return
    await for_each_org(
        graph_provider, "stale_sync_repair", functools.partial(_repair_org_stale_syncs, graph_provider, logger), logger,
    )


async def repair_stale_syncs_forever(
    graph_provider: IGraphDBProvider, logger: logging.Logger, *, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    """Every STALE_SYNC_REPAIR_INTERVAL_SEC, mark failed the syncs whose process died, so a connector does not show
    "syncing" until a restart or a Stop. Several processes may run it: the repair's write is conditional, so one wins."""
    while True:
        await sleep(STALE_SYNC_REPAIR_INTERVAL_SEC)
        try:
            await repair_stale_syncs(graph_provider, logger)
        except Exception as e:
            error_class.log_failure(logger, "stale_sync_repair.failed", e, level=logging.WARNING, include_error_text=False)


# How long ``recheck_skipped_sync_state`` keeps looking at the runs the start-up sweep left for a lease that looked live.
RECHECK_WINDOW_SEC = 600


async def recheck_skipped_sync_state(
    graph_provider: IGraphDBProvider, logger: logging.Logger, ids: set[str], ttl: float, *,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    """Look again at the runs the start-up sweep left because their lease still looked live.

    A process restarted inside the lease TTL finds the dead process's own lease there. The boot resume leaves that run for
    the same reason, and the periodic stale repair only runs with several processes, so on one process nothing else would
    free it: the connector would show "syncing", refuse every sync, and the full sync it owed would be lost. So once the
    lease could have expired (TTL + 2 s), and again every TTL + 2 s while some still look live (the dead process may have
    used a longer TTL) for ``RECHECK_WINDOW_SEC``: a run whose lease is gone is marked failed and queued with what it owed
    (``repair_stale_sync``), and a holder that still renews keeps its run. Each pass looks only at what the last one left
    undecided; a pass that cannot read the leases or the graph decides nothing."""
    pending = set(ids)
    pause = max(float(ttl), 0.0) + 2
    for _ in range(max(1, int(RECHECK_WINDOW_SEC // pause))):
        if not pending:
            return
        await sleep(pause)
        found: set[str] = set()
        settled: set[str] = set()
        try:
            failed = await for_each_org(
                graph_provider, "stale_sync_recheck",
                functools.partial(_recheck_org_skipped, graph_provider, logger, pending, found, settled), logger,
                raise_on_error=True,
            )
        except Exception as e:
            error_class.log_failure(logger, "stale_sync_recheck.failed", e, level=logging.WARNING, include_error_text=False)
            continue
        pending -= settled
        if not failed:
            pending &= found  # no longer running or locked: something else settled it
    if pending:
        logger.warning("stale_sync_recheck.still_held", extra={"connectors": len(pending)})


async def _recheck_org_skipped(
    graph_provider: IGraphDBProvider, logger: logging.Logger, only: set[str], found: set[str], settled: set[str], org_id: str,
) -> None:
    """One org's pass of ``recheck_skipped_sync_state``, under that org. Every write is conditional on the row still showing
    what was read, so a run that started since keeps it.

    Both reads raise on failure: Neo4j and Arango otherwise answer a failed read with [], which reads as "nothing running" and
    would end the looking, or, for the status read alone, turn a dead full sync caught in its prep into a locked-only row that is
    unlocked to IDLE without the full sync it owes. A running status is never unlocked as locked-only for the same reason."""
    stuck = [d for d in of_org(await graph_provider.get_nodes_by_field_in(
        CollectionNames.APPS.value, "status", _RUNNING_STATUSES, _STALE_CHECK_FIELDS, raise_on_error=True,
    ), org_id) if d.get("id") in only]
    stuck_ids = {d["id"] for d in stuck}
    locked = [d for d in of_org(await graph_provider.get_nodes_by_field_in(
        CollectionNames.APPS.value, "isLocked", [True], ["id", "status", "orgId", "updatedAtTimestamp"], raise_on_error=True,
    ), org_id) if d.get("id") in only and d["id"] not in stuck_ids]
    found |= stuck_ids | {d["id"] for d in locked}
    # Running, but not in the status read (it changed between the two reads): the next pass repairs it as a run, with its flags.
    docs = stuck + [d for d in locked if d.get("status") not in _RUNNING_STATUSES]
    coordinator = get_coordinator()
    if not docs or coordinator is None or not getattr(coordinator, "reports_liveness", True):
        return
    here_or_unknown = {d["id"]: _running_here_or_unknown(coordinator, d["id"]) for d in docs}
    settled |= {cid for cid, here in here_or_unknown.items() if here}  # a run of this process, started since the boot: not the dead one
    docs = [d for d in docs if here_or_unknown[d["id"]] is False]  # None: cannot say, so looked at again on the next pass
    try:
        live = await coordinator.peek_many({d["id"] for d in docs})
        stops = await coordinator.recorded_stops({d["id"] for d in docs})
    except Exception as e:
        error_class.log_failure(logger, "stale_sync_recheck.failed", e, level=logging.WARNING, include_error_text=False, step="read_leases")
        return
    now = coordination_now_ms()
    repaired: list[str] = []
    try:
        for doc in docs:
            cid = doc["id"]
            if cid in live:
                continue
            if cid in stuck_ids:
                # Stopped by a person after it started (the stop route only records a stop for a run held elsewhere): failed and
                # IDLE, keeping a full sync it owes, as the route writes for a stop with nothing running. Nothing is started.
                stopped = stops.get(cid, -1) >= int(doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT) or 0)
                if await repair_stale_sync(graph_provider, cid, doc, now, owe_resync=not stopped, requeue=True) and not stopped:
                    repaired.append(cid)
            else:
                updates: dict[str, Any] = {"isLocked": False, "updatedAtTimestamp": now}
                if doc.get("status") != "DELETING":
                    updates["status"] = AppStatus.IDLE.value
                await graph_provider.update_node_fields_if_match(
                    cid, CollectionNames.APPS.value, updates,
                    {"isLocked": True, "status": doc.get("status"), "updatedAtTimestamp": doc.get("updatedAtTimestamp")},
                )
            settled.add(cid)  # written, or a newer write won: either way no longer the dead run's row
    finally:
        # A later write that fails must not drop the wake of a row already queued: it is settled, so no pass looks at it again.
        if repaired:
            logger.warning("stale_sync_recheck.repaired", extra={"repaired": len(repaired)})
            task = spawn_detached(_wake_queued_start(graph_provider, logger, repaired, org_id), name="stale_sync_recheck_wake")
            _REPAIR_WAKES.add(task)
            task.add_done_callback(_REPAIR_WAKES.discard)


def _start_recheck(app_container: ConnectorAppContainer, graph_provider: IGraphDBProvider, logger: logging.Logger, skipped: set[str] | None) -> None:
    """Start ``recheck_skipped_sync_state`` for what the sweep skipped, held until shutdown cancels it."""
    if not skipped:
        return
    ttl = getattr(get_coordinator(), "ttl_sec", 0) or 0
    task = spawn_detached(recheck_skipped_sync_state(graph_provider, logger, skipped, ttl), name="stale_sync_recheck")
    _hold_takeover_task(app_container, task)


async def _requeue_generated_code_forever(
    app_container: ConnectorAppContainer, graph_provider: IGraphDBProvider, logger: logging.Logger,
    *, sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    """Run the generated-code re-queue now and every ``INTERVAL_SECONDS`` (``migrations.file_type_requeue.generated``)."""
    from uuid import uuid4

    from app.migrations.file_type_requeue.generated import (
        INTERVAL_SECONDS,
        LEASE_KEY,
        LEASE_TTL_SECONDS,
        run_generated_requeue,
    )
    from app.modules.indexing.vector_membership_backfill import (
        VectorMembershipBackfillLeaderLock,
    )

    while True:
        try:
            lock = VectorMembershipBackfillLeaderLock(
                logger, await MessagingUtils._get_redis_config(app_container), f"generated_code_requeue:{uuid4().hex}",
                ttl_seconds=LEASE_TTL_SECONDS, key=LEASE_KEY,
            )
            try:
                await run_generated_requeue(
                    app_container.config_service(), graph_provider, app_container.kafka_service(), logger, lock=lock,
                )
            finally:
                await lock.close()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            error_class.log_failure(logger, "generated_code_requeue.failed", e, level=logging.WARNING, include_error_text=False)
        await sleep(INTERVAL_SECONDS)


async def _open_claim_store(app_container: ConnectorAppContainer, logger: logging.Logger) -> ResumeClaimStore | None:
    """The claim store, opened by phase B. None: this mode needs none (one process). A store that is configured and cannot be
    reached is waited for, asked again every few seconds: nothing resumes unclaimed meanwhile, on any pod
    (``CONNECTOR_RESUME_WITHOUT_CLAIM`` is the operator's way out)."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            redis_config = await MessagingUtils._get_redis_config(app_container)
            store = await ResumeClaimStore.open(logger, redis_config)
            STATUS.store_shut_since = None
            return store
        except StoreUnavailable:
            pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            error_class.log_failure(logger, "resume_claim.config_unavailable", e, level=logging.WARNING, include_error_text=False)
        STATUS.store_shut_since = STATUS.store_shut_since or loop.time()
        await asyncio.sleep(OPEN_RETRY_SECONDS)


# How long the start-up sweep waits for the claim store before it is deferred behind it (see ``_post_startup``).
SWEEP_STORE_WAIT_SECONDS = 5.0


def _claim_store_task(app_container: ConnectorAppContainer, logger: logging.Logger) -> asyncio.Task:
    """The one attempt chain that opens the claim store, started by the start-up sweep (its stamps are on the store's clock) and
    joined by phase B. Result: the store, or None when this mode needs none."""
    task = getattr(app_container, "resume_store_task", None)
    if not isinstance(task, asyncio.Task):

        async def open_once() -> ResumeClaimStore | None:
            expect_store()
            if resume_without_claim():
                store_decided()
                own_clock_only()
                return None
            store = await _open_claim_store(app_container, logger)
            store_decided()
            return store

        task = spawn_detached(open_once(), name="resume_claim_store")
        app_container.resume_store_task = task
        _hold_takeover_task(app_container, task)
    return task


async def _sweep_stale_state(app_container: ConnectorAppContainer, graph_provider: IGraphDBProvider, logger: logging.Logger) -> None:
    """The start-up sweep, run once the claim store is open.

    It stamps the interruption (finish time, flags) that a peer's marker is later compared with: on the claim store's clock, so the
    store is opened first (phase B joins the same attempt chain). If it is not open within ``SWEEP_STORE_WAIT_SECONDS`` the sweep is
    deferred behind it, and phase B waits for the sweep before it decides anything: nothing is stamped from the pod's clock, nothing
    resumes unclaimed, the rows stay as the crash left them (a dead SYNCING row is still resumed, from its lease) and a user's sync of
    such a row is refused until the store answers."""
    try:
        store_task = _claim_store_task(app_container, logger)
        done, _ = await asyncio.wait({store_task}, timeout=SWEEP_STORE_WAIT_SECONDS)
        if done:
            _start_recheck(app_container, graph_provider, logger, await reset_stale_sync_state(graph_provider, logger))
            return
        logger.warning("Start-up sweep of stale sync state deferred until the claim store opens")

        async def sweep_after_store() -> None:
            await asyncio.shield(store_task)
            _start_recheck(app_container, graph_provider, logger, await reset_stale_sync_state(graph_provider, logger))

        sweep = spawn_detached(sweep_after_store(), name="stale_sync_sweep")
        app_container.resume_sweep_task = sweep
        _hold_takeover_task(app_container, sweep)
    except Exception as e:
        logger.error(f"Stale sync-state sweep failed: {error_text(e)}", exc_info=True)


# Pauses between the attempts to put the store-clock time next to a pod-clock start (the last one repeats), and how long they go on.
_CORRECTION_PAUSES = (2.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0)
_CORRECTION_GIVE_UP_SECONDS = 3600.0


async def _correct_one(b: "_Built", store: ResumeClaimStore, logger: logging.Logger) -> bool:
    """One attempt for one connector. True: nothing is left to do for it (written, or the row no longer shows this run's start, or it
    is gone); False: try again (the start write has not landed, the write failed)."""
    got = pod_clock_starts().get(b.connector_id)
    if got is None:
        return True
    written, raw = got
    try:
        with for_org(str(b.org_id), job="resume_sync"):
            applied = await b.graph_provider.update_node_fields_if_match(
                b.connector_id, CollectionNames.APPS.value,
                {START_AT_STORE: raw + store.clock_offset_ms, START_AT_STORE_FOR: written, START_CLOCK: "store"},
                {ConnectorStateKeys.LAST_SYNC_STARTED_AT: written, START_CLOCK: "pod"},
            )
            if applied:
                forget_pod_clock_start(b.connector_id, written)
                return True
            doc = await b.graph_provider.get_document(b.connector_id, CollectionNames.APPS.value, raise_on_error=True)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        error_class.log_failure(
            logger, "resume_claim.start_clock_failed", e, level=logging.WARNING, include_error_text=False, connector_id=b.connector_id
        )
        return False
    shown = int((doc or {}).get(ConnectorStateKeys.LAST_SYNC_STARTED_AT) or 0) if isinstance(doc, dict) else None
    if shown is None or shown >= written and (shown > written or (doc or {}).get(START_CLOCK) != "pod"):
        # The row is gone, a later run's start is on it, or this start is already on the store's clock: the mark is not this process's to fix.
        forget_pod_clock_start(b.connector_id, written)
        return True
    return False  # the row does not show this start yet (its write is still in flight), or the compare-and-set lost to a heartbeat


async def _correct_pod_clock_starts(built: "list[_Built]", store: ResumeClaimStore | None, logger: logging.Logger) -> bool:
    """Runs this process started before the claim store's clock was known wrote their start from the pod's clock and marked the row
    ``syncStartClock=pod`` (every pod reads that as "about then", see ``UNKNOWN_START_SKEW_SECONDS``). Now the store's clock is known: the
    same moment on it is written next to the original (the run's heartbeat is keyed on the original, which is left as it is), only while
    the row still shows that run's start. Returns whether any connector is left to retry (``_retry_pod_clock_corrections`` does)."""
    if store is None or not pod_clock_starts():
        return False
    left = False
    for b in built:
        if b.connector_id in pod_clock_starts() and not await _correct_one(b, store, logger):
            left = True
    return left


async def _retry_pod_clock_corrections(built: "list[_Built]", store: ResumeClaimStore, logger: logging.Logger) -> None:
    """The attempts after phase B's first: the writer's own start may land after it, or its write fail. Until every start is corrected or
    gone, or an hour has passed (by then a pod-clock start no longer covers anything: ``UNKNOWN_START_SKEW_SECONDS``)."""
    loop = asyncio.get_running_loop()
    end = loop.time() + _CORRECTION_GIVE_UP_SECONDS
    attempt = 0
    while loop.time() < end:
        await asyncio.sleep(_CORRECTION_PAUSES[min(attempt, len(_CORRECTION_PAUSES) - 1)])
        attempt += 1
        if not await _correct_pod_clock_starts(built, store, logger):
            return


async def _boot_resume_monitor(logger: logging.Logger) -> None:
    """Gauges every few seconds, and the ERROR line: once the store has been out for 60 s, then every 10 minutes."""
    loop = asyncio.get_running_loop()
    last_log: float | None = None
    while STATUS.active:
        try:
            publish_status_metrics()
        except Exception as e:
            error_class.log_failure(logger, "boot_resume.metrics_failed", e, level=logging.WARNING, include_error_text=False)
        since = STATUS.store_shut_since
        if since is None:
            last_log = None
        else:
            now = loop.time()
            if now - since >= ERROR_AFTER_SECONDS and (last_log is None or now - last_log >= ERROR_EVERY_SECONDS):
                last_log = now
                log_event(
                    logger, "boot_resume.waiting_for_store", level=logging.ERROR,
                    connectors=STATUS.remaining + STATUS.waiters, longest_wait_s=int(now - since),
                )
        if STATUS.state() is None:
            STATUS.active = False
            break
        await asyncio.sleep(5.0)
    publish_status_metrics()



async def _owed_since_ms(config_service, connector_id: str, app: dict) -> int:  # noqa: ANN001
    """When this connector was last interrupted, for ordering against a peer's resume marker.

    0: nothing owed, so any marker skips it. A flag with no finish time, and a connector with no
    schedule of its own (webhook strategy: the boot resume is its only catch-up), are owed
    always: no marker skips them.
    """
    if await ConnectorFactory.is_webhook_sync_strategy(config_service, connector_id):
        return OWED_ALWAYS
    if app.get(ConnectorStateKeys.PENDING_FULL_SYNC) or app.get(ConnectorStateKeys.PENDING_RESYNC):
        return int(app.get(ConnectorStateKeys.LAST_SYNC_FINISHED_AT) or OWED_ALWAYS)
    return 0


async def _queue_failed_start(graph_provider: IGraphDBProvider, logger: logging.Logger, connector_id: str) -> None:
    """A failed start is queued first (status and flag, as the capacity gate does), so the drain really finds it: it selects
    on QUEUED. A covered one is left alone, since a flag would make the run already serving it repeat, and so is a connector
    that could not be built: the drain would re-publish an init that fails the same way."""
    try:
        # Not over a run in progress (``queue_behind_run`` records the request on it instead): a blind QUEUED stopped that run.
        await queue_behind_run(graph_provider, connector_id, logger=logger, trigger="failed_start")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        error_class.log_failure(
            logger, "resume_claim.queue_failed_start", e, level=logging.ERROR, include_error_text=False, connector_id=connector_id
        )



def _hold_takeover_task(app_container: ConnectorAppContainer, task: asyncio.Task) -> None:
    """Held for the service's life: shutdown cancels it before the producer and the config service go."""
    takeovers = getattr(app_container, "resume_takeover_tasks", None)
    if not isinstance(takeovers, set):
        takeovers = set()
        app_container.resume_takeover_tasks = takeovers
    takeovers.add(task)
    task.add_done_callback(takeovers.discard)


# After a takeover queued a start that failed: the pauses before each drain pass (a pass is declined while another
# process drains, or finds no free budget), about seven minutes in all. A connector still owed after that waits for the
# next sync to end, as before.
_WAKE_PAUSES = (0.0, 5.0, 15.0, 30.0, 60.0, 60.0, 60.0, 60.0, 60.0, 60.0)


async def _wake_queued_start(
    graph_provider: IGraphDBProvider, logger: logging.Logger, connector_ids: str | list[str], org_id: str,
) -> None:
    """Release connectors a takeover or the stale repair queued, without waiting for another sync to end. Retried while any
    of them stays queued."""
    waiting = [connector_ids] if isinstance(connector_ids, str) else list(connector_ids)
    with for_org(str(org_id), job="resume_sync"):
        for pause in _WAKE_PAUSES:
            await asyncio.sleep(pause)
            try:
                await drain_queued_syncs(graph_provider, logger)
                # A drain that published it has not started it: a consumer at capacity queues it again. It is watched
                # until it leaves the queue (a drain's own grace stops a republish of one that is not flagged).
                still = []
                for connector_id in waiting:
                    doc = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
                    if doc and doc.get("status") == AppStatus.QUEUED.value:
                        still.append(connector_id)
                waiting = still
                if not waiting:
                    return  # started, or gone
            except asyncio.CancelledError:
                raise
            except Exception as e:
                error_class.log_failure(
                    logger, "resume_claim.wake_failed", e, level=logging.WARNING, include_error_text=False,
                    connector_id=",".join(waiting),
                )


# Organizations resumed at once at boot.
RESUME_ORG_CONCURRENCY = 8
# Connectors built at once in one organization.


@dataclass
class _Built:
    """A connector phase A built and put in ``connectors_map``: what phase B needs to resume it."""

    org_id: str
    connector_id: str
    connector_name: str
    app: dict
    config_service: Any
    graph_provider: IGraphDBProvider


def _row_view(app: dict | None) -> RowView:
    if app is None:
        return RowView(status=ROW_GONE)  # deleted since the traversal: nothing is resumed
    return RowView(
        status=str(app.get("status") or "IDLE"),
        flagged=bool(app.get(ConnectorStateKeys.PENDING_FULL_SYNC) or app.get(ConnectorStateKeys.PENDING_RESYNC)),
        # A start written from a pod's clock only says "about then" until the pod that wrote it puts the store-clock time next to it. That
        # time counts only for the start it was made for: an older pod's run start (one that knows nothing of it) leaves it behind.
        last_started_ms=int(
            (app.get(START_AT_STORE) if (
                app.get(START_CLOCK) == "store" and app.get(START_AT_STORE)
                and app.get(START_AT_STORE_FOR) == app.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT)
            ) else None)
            or app.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT) or 0
        ),
        start_unknown=app.get(START_CLOCK) == "pod",
        started_raw_ms=int(app.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT) or 0),
        updated_ms=int(app.get("updatedAtTimestamp") or 0),
        heartbeat_pod=app.get(HB_CLOCK) == "pod",
        hb_seen_value=int(app.get(HB_SEEN_VALUE) or 0),
        hb_seen_at_ms=int(app.get(HB_SEEN_AT) or 0),
    )


async def _lease_held(connector_id: str, logger: logging.Logger) -> bool | None:
    """Whether a sync lease is held for the connector (True: a run is alive somewhere; False: none is, so a SYNCING row is a
    dead run's). None: the coordinator cannot say (it reports no liveness, or the read failed)."""
    coordinator = get_coordinator()
    if coordinator is None or not getattr(coordinator, "reports_liveness", False):
        return None
    try:
        return connector_id in await coordinator.peek_many({connector_id})
    except Exception as e:
        error_class.log_failure(logger, "resume_claim.lease_read_failed", e, level=logging.WARNING, include_error_text=False, connector_id=connector_id)
        return None


def _resume_order(owed: int, app: dict) -> int:
    """Owed rows first (an interrupted run), then those no schedule covers (webhook), then the rest."""
    if 0 < owed < OWED_ALWAYS or (app.get(ConnectorStateKeys.PENDING_FULL_SYNC) or app.get(ConnectorStateKeys.PENDING_RESYNC)):
        return 0
    return 1 if owed == OWED_ALWAYS else 2


async def _build_connectors(app_container: ConnectorAppContainer, data_store: GraphDataStore = None) -> list[_Built] | None:
    """Phase A of the boot resume: build every enabled connector, unstarted, into ``connectors_map``. No claim-store I/O at
    all, so the consumers that need the map start in init time whatever the store is doing. None: nothing could be listed."""
    logger = app_container.logger()
    graph_provider = data_store.graph_provider
    with system("resume_sync"):
        orgs = await graph_provider.get_all_orgs(active=True)
    if not orgs:
        logger.info("No organizations found in the system")
        return []
    logger.info("Found %d organizations in the system", len(orgs))
    if not hasattr(app_container, "connectors_map"):
        app_container.connectors_map = {}
    built: list[_Built] = []

    async def _build_org(org: dict) -> None:
        org_id = org.get("_key") or org.get("id")
        if not org_id:
            logger.warning("Skipping an organization with no id")
            return
        with for_org(str(org_id), job="resume_sync"):
            enabled_apps = await graph_provider.get_org_apps(org_id)
            logger.info("Processing organization %s with account type %s", org_id, org.get("accountType", AccountType.INDIVIDUAL.value))
            users = await graph_provider.get_users(org_id, active=True)
            if not users:
                logger.info("No users found for organization %s", org_id)
                return
            logger.info("Found %d users for organization %s", len(users), org_id)
            config_service, org_data_store = await scope_org_resources(app_container, data_store, org_id)

            async def _init_app(app: dict) -> None:
                connector_id = app.get("_key")
                connector_name = app["type"].lower().replace(" ", "")
                # Same lock the lazy-init paths use, and the map is filled as soon as the instance exists: startup can take
                # seconds, and a request arriving in that window used to build a second instance.
                async with connector_init_lock(connector_id):
                    if app_container.connectors_map.get(connector_id) is not None:
                        return
                    try:
                        connector, _ = await ConnectorFactory.create_and_start_sync(
                            name=connector_name,
                            logger=logger,
                            data_store_provider=org_data_store,
                            config_service=config_service,
                            connector_id=connector_id,
                            scope=app.get("scope", "personal"),
                            created_by=app.get("createdBy", ""),
                            org_id=org_id,
                            data_entities_processor_cls=get_data_entities_processor_cls(),
                            notification_service=app_container.connector_notification_service(),
                            start_sync=False,
                            return_outcome=True,
                        )
                    except Exception as e:
                        logger.error(f"Failed to initialize {connector_name} ({connector_id}) for org {org_id}: {error_text(e)}", exc_info=True)
                        return
                    if connector:
                        app_container.connectors_map[connector_id] = connector
                if connector:
                    logger.info(f"{connector_name} connector (id: {connector_id}) initialized for org %s", org_id)
                    built.append(_Built(str(org_id), connector_id, connector_name, app, config_service, graph_provider))

            results = await asyncio.gather(*[_init_app(app) for app in enabled_apps], return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result

    org_slots = asyncio.Semaphore(RESUME_ORG_CONCURRENCY)

    async def _bounded(org: dict) -> None:
        async with org_slots:
            await _build_org(org)

    results = await asyncio.gather(*[_bounded(org) for org in orgs], return_exceptions=True)
    failed = 0
    for org, result in zip(orgs, results, strict=True):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            failed += 1
            error_class.log_failure(
                logger, "resume_sync.org_failed", result, level=logging.ERROR, include_error_text=False,
                org_id=org.get("_key") or org.get("id"),
            )
    if failed:
        logger.error("Connectors were not built for %d of %d organizations", failed, len(orgs))
    return built


async def _resume_phase(app_container: ConnectorAppContainer, built: list[_Built]) -> bool:
    """Phase B of the boot resume: claim each built connector and publish its start. Runs detached, after the consumers are up.
    Everything that waits for the claim store waits here, where nothing else depends on it. Returns once every connector has
    been decided; connectors behind a holder carry on in takeover waiters."""
    logger = app_container.logger()
    STATUS.reset()
    if not built:
        return True
    STATUS.active = True
    STATUS.remaining = len(built)
    _hold_takeover_task(app_container, spawn_detached(_boot_resume_monitor(logger), name="boot_resume_monitor"))
    claim: ResumeClaim | None = None
    try:
        store: ResumeClaimStore | None = None
        if resume_without_claim():
            STATUS.unclaimed = True
            logger.warning(
                "CONNECTOR_RESUME_WITHOUT_CLAIM is set: every connector resumes in this process without the claim, "
                "so a rollout may resume one twice"
            )
        else:
            store = await asyncio.shield(_claim_store_task(app_container, logger))
        sweep = getattr(app_container, "resume_sweep_task", None)
        if isinstance(sweep, asyncio.Task):
            # The sweep was deferred behind the store (it was not open in time): it has stamped its interruptions by now, and
            # what it flagged is what the decisions below read.
            await asyncio.shield(sweep)
            for b in built:
                with for_org(str(b.org_id), job="resume_sync"):
                    b.app = await _current_app(b.graph_provider, logger, b.connector_id, b.app) or b.app
        if store is not None:
            claim = ResumeClaim(logger, store)
            app_container.resume_claim = claim
        if store is not None and await _correct_pod_clock_starts(built, store, logger):
            _hold_takeover_task(
                app_container, spawn_detached(_retry_pod_clock_corrections(built, store, logger), name="pod_clock_start_correction")
            )
        owed_of = {b.connector_id: await _owed_since_ms(b.config_service, b.connector_id, b.app) for b in built}
        ordered = sorted(built, key=lambda b: _resume_order(owed_of[b.connector_id], b.app))
        slots = asyncio.Semaphore(32)

        async def _one(b: _Built) -> None:
            try:
                async with slots:
                    await _resume_connector(app_container, claim, b, owed_of[b.connector_id], logger)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                error_class.log_failure(
                    logger, "resume_claim.connector_failed", e, level=logging.ERROR, include_error_text=False, connector_id=b.connector_id
                )
            finally:
                STATUS.remaining -= 1

        results = await asyncio.gather(*[_one(b) for b in ordered], return_exceptions=True)
        for r in results:
            if isinstance(r, asyncio.CancelledError):
                raise r
        logger.info("Boot resume decided for %d connectors", len(built))
        return True
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error("Error during sync service resumption: %s", type(e).__name__)
        return False


async def _resume_connector(
    app_container: ConnectorAppContainer, claim: ResumeClaim | None, b: _Built, owed: int, logger: logging.Logger
) -> None:
    connector_id = b.connector_id

    def _org() -> Any:  # noqa: ANN401
        # Detached tasks start with no org bound, and the publish reads the graph.
        return for_org(str(b.org_id), job="resume_sync")

    async def _read_row() -> RowView:
        with _org():
            app = await _current_app(b.graph_provider, logger, connector_id, b.app)
            view = _row_view(app)
        written = uncorrected_pod_clock_start(connector_id)
        if written is not None:
            # This process took a start stamp before the store's clock was known and the row may not show it (or its mark) yet:
            # the start is "about then" (its pod-clock time), never started again within that.
            view = replace(view, start_unknown=True, last_started_ms=max(view.last_started_ms, written[0]) if view.start_unknown else written[0])
        if view.status in ("SYNCING", "FULL_SYNCING"):
            view = replace(view, leased=await _lease_held(connector_id, logger))
            if view.leased is None and view.heartbeat_pod and app is not None:
                # No lease answer and a heartbeat written from a pod clock: note it (on the store's clock) so that a later reader can tell,
                # from this note alone, whether it has stopped. Until then the run is taken as alive.
                try:
                    with _org():
                        if await observe_pod_heartbeat(b.graph_provider, connector_id, app, coordination_now_ms()):
                            view = replace(view, hb_seen_value=view.updated_ms, hb_seen_at_ms=coordination_now_ms())
                except Exception as e:
                    error_class.log_failure(logger, "resume_claim.heartbeat_note_failed", e, level=logging.WARNING, include_error_text=False, connector_id=connector_id)
        return view

    async def _publish(token: str | None) -> StartOutcome:
        with _org():
            return await _publish_startup_resync(
                app_container, b.config_service, logger,
                connector_name=b.connector_name, connector_id=connector_id, org_id=b.org_id,
                app=await _current_app(b.graph_provider, logger, connector_id, b.app),
                graph_provider=b.graph_provider, resume_token=token,
            )

    async def _owe_catch_up() -> bool:
        with _org():
            app = await b.graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)  # a read that fails raises
            if app is None:
                return True  # deleted since: nothing is owed
            if app.get("status") not in ("SYNCING", "FULL_SYNCING"):
                return False
            if not resumes_interrupted_full_sync(app) and await ConnectorFactory.is_manual_sync_strategy(b.config_service, connector_id):
                return True  # MANUAL: nothing to catch up, as for the publish (``_publish_startup_resync``); a filter save alone starts nothing
            return await owe_catch_up_on_live_run(b.graph_provider, connector_id, app)

    async def _queue_failed() -> None:
        with _org():
            await _queue_failed_start(b.graph_provider, logger, connector_id)
            if not getattr(app_container, "resume_closing", False):
                # The startup drain ran before this: with no other sync to end, nothing would release the connector it
                # just queued. A task of its own.
                _hold_takeover_task(
                    app_container,
                    spawn_detached(_wake_queued_start(b.graph_provider, logger, connector_id, b.org_id), name=f"resume_wake_{connector_id}"),
                )

    with _org():
        row = _row_view(await _current_app(b.graph_provider, logger, connector_id, b.app))
    if claim is None:
        # No claim (one process, or the operator's override): every connector resumes here, except one a run or the drain has.
        if row.status in ("SYNCING", "FULL_SYNCING", "QUEUED", ROW_GONE):
            return
        outcome = await _publish(None)
        if outcome is StartOutcome.FAILED:
            await _queue_failed()
        return
    job = ResumeJob(connector_id, owed, _read_row, _publish, _queue_failed, _owe_catch_up)
    if await claim.resume_one(job):
        claim.spawn_waiter(job, hold_task=lambda t: _hold_takeover_task(app_container, t))


async def resume_sync_services(app_container: ConnectorAppContainer, data_store: GraphDataStore = None) -> bool:
    """Both phases in order, for a caller that has no consumers to start in between."""
    logger = app_container.logger()
    try:
        built = await _build_connectors(app_container, data_store)
    except Exception as e:
        logger.error("Error during sync service resumption: %s", error_text(e))
        logger.error("Detailed error traceback:\n%s", traceback.format_exc())
        return False
    if built is None:
        return False
    return await _resume_phase(app_container, built)



async def _current_app(
    graph_provider: IGraphDBProvider | None, logger: logging.Logger, connector_id: str, snapshot: dict | None
) -> dict | None:
    """The app doc as it is now, not as the boot traversal read it.

    That read came before the connector's init (OAuth, a live connection test),
    which can take seconds while the API already serves requests, and a stop in
    that window clears pendingResync in the database, not in the snapshot.

    If the read fails, the snapshot is used. Not resuming would leave the marks
    set with nothing published until the next boot. Publishing is safe: the
    event is marked bootResume, and the start handler reads the doc again
    before it queues or deletes anything (``event_service._handle_start_sync``).
    """
    if graph_provider is None:
        return snapshot
    try:
        # raise_on_error: by default a failed read answers None, which reads as
        # "no such connector" and would skip a resume that is owed. None from
        # here means the doc is gone, and nothing is resumed.
        return await graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, raise_on_error=True
        )
    except Exception as e:
        logger.warning(
            f"Could not re-read {connector_id} before resuming it; publishing the "
            f"resume anyway, the start handler checks it again: {error_text(e)}"
        )
        return snapshot


async def _publish_startup_resync(
    app_container: ConnectorAppContainer,
    config_service,
    logger: logging.Logger,
    *,
    connector_name: str,
    connector_id: str,
    org_id: str,
    app: dict | None = None,
    graph_provider: IGraphDBProvider | None = None,
    resume_token: str | None = None,
) -> StartOutcome:
    """Hand a startup sync to whichever process consumes sync events.

    Respects the MANUAL strategy, which the event handler deliberately does not:
    that path also carries the user's resync button, and MANUAL means "not on a
    schedule", not "never". The one exception is a full sync a restart cut
    short, which resumes (``resumes_interrupted_full_sync``).

    Publishing rather than sharding by hash keeps this a single pass with no
    shard-count to get wrong, and the consumer's capacity gate meters the
    arrivals so a large fleet does not stampede one of them.

    Says what became of it: STARTED when the dispatcher accepted the resume, NOT_REQUESTED when none
    was wanted (MANUAL, nothing owed), DECLINED for everything else, so the caller does not record
    a resume that did not happen. ``resume_token`` is the claim's licence: the consumer redeems it before it starts the run.
    """
    try:
        manual = await ConnectorFactory.is_manual_sync_strategy(config_service, connector_id)
        if manual:
            if not resumes_interrupted_full_sync(app) or not resumes_interrupted_full_sync(
                await _current_app(graph_provider, logger, connector_id, app)
            ):
                logger.info(
                    f"Not resuming {connector_name} {connector_id}: sync strategy is MANUAL"
                )
                return StartOutcome.NOT_REQUESTED
            logger.info(
                f"Resuming {connector_name} {connector_id}: sync strategy is MANUAL, "
                "but a restart cut its full sync short"
            )
        dispatcher = get_dispatcher()
        if dispatcher is None:
            logger.warning(
                f"No sync dispatcher configured; cannot resume {connector_id}"
            )
            return StartOutcome.FAILED
        result = await dispatcher.submit(
            SyncSpec(
                connector_id=connector_id,
                connector_name=connector_name,
                org_id=org_id,
                boot_resume=manual,
                trigger="resume",
                resume_licence=resume_token,
                resume_over_run=JUDGED_RUN.get() if resume_token else None,
            )
        )
        logger.info(f"Startup resync for {connector_id}: {result.value}")
        if result is SubmitResult.ACCEPTED:
            return StartOutcome.STARTED
        # A run is already in flight for it: it covers the resume, and flagging it would make that run repeat.
        return StartOutcome.COVERED if result is SubmitResult.DECLINED_RUNNING else StartOutcome.FAILED
    except Exception as e:
        error_class.log_failure(
            logger, "resume_claim.publish_failed", e, level=logging.ERROR, include_error_text=False, connector_id=connector_id
        )
        return StartOutcome.FAILED


async def _start_services_after_resume(
    app_container: ConnectorAppContainer, graph_provider: IGraphDBProvider, data_store: GraphDataStore, logger: logging.Logger
) -> asyncio.Task | None:
    """Phase A (build every connector), the consumers, the drain; phase B (the claim) detached behind them.

    The order is the contract: ``connectors_map`` is full before the consumers handle an event (entity.py skips a connector
    that is not built). Nothing here touches the claim store, so the consumers and the drain start in init time whatever the
    store is doing. The claim waits where it cannot hold anything up: in phase B."""
    built: list[_Built] | None = None
    try:
        built = await _build_connectors(app_container, data_store)
    except Exception as e:
        logger.error(f"Error during sync service resumption: {error_text(e)}")

    try:
        consumers = await start_kafka_consumers(app_container, graph_provider)
        app_container.kafka_consumers = consumers
        logger.info("All message consumers started successfully")

        coordinator = get_coordinator()
        if coordinator is not None:
            app_container.sync_reaper_task = start_sync_reaper(graph_provider, coordinator, logger)
    except Exception as e:
        logger.error(f"Failed to start message consumers: {error_text(e)}", exc_info=True)

    phase_b: asyncio.Task | None = None
    if built:
        phase_b = spawn_detached(_resume_phase(app_container, built), name="resume_phase")
        _hold_takeover_task(app_container, phase_b)

    # Anything parked at the concurrency limit when the process went down
    # has no finishing sync to release it, so it would sit QUEUED forever.
    try:
        await drain_queued_syncs(graph_provider, logger)
    except Exception as e:
        logger.error(f"Could not release queued syncs at startup: {error_text(e)}")
    return phase_b


async def initialize_connector_registry(app_container: ConnectorAppContainer):
    """Initialize and sync connector registry with database"""
    logger = app_container.logger()
    logger.info("Initializing Connector Registry...")

    try:
        registry = get_connector_registry_cls()(app_container)

        register_extra_connectors()
        ConnectorFactory.initialize_beta_connector_registry()
        # Register connectors using generic factory
        available_connectors = ConnectorFactory.list_connectors()
        for connector_class in available_connectors.values():
            registry.register_connector(connector_class)
        logger.info("Connectors registered")
        logger.info(f"Registered {len(registry._connectors)} connectors")

        # Sync with database
        await registry.sync_with_database()
        logger.info("Connector registry synchronized with database")

        return registry

    except Exception as e:
        logger.error(f"Error initializing connector registry: {error_text(e)}")
        raise

async def start_messaging_producer(app_container: ConnectorAppContainer) -> None:
    """Start messaging producer and attach it to container"""
    logger = app_container.logger()

    try:
        broker_type = get_message_broker_type()
        logger.info(f"Starting Messaging Producer (broker: {broker_type})...")

        producer_config = await MessagingUtils.create_producer_config(app_container)

        messaging_producer = MessagingFactory.create_producer(
            broker_type=broker_type,
            logger=logger,
            config=producer_config
        )
        await messaging_producer.initialize()

        app_container.messaging_producer = messaging_producer

        # Built here because it needs the producer; used by /sync/stop and by
        # anything that triggers a sync from inside this process.
        set_dispatcher(build_sync_dispatcher(logger, messaging_producer))

        # Wire the producer into KafkaService for connector operations
        kafka_service = app_container.kafka_service()
        kafka_service.set_producer(messaging_producer)

        logger.info("Messaging producer started and attached to container")

    except Exception as e:
        logger.error(f"Error starting messaging producer: {error_text(e)}")
        raise

# Consumers every connector depends on; health fails without them. The code
# graph's consumer and reconciler are optional: without them connectors still
# sync, so health reports them as degraded rather than failing the service.
_REQUIRED_CONSUMERS = frozenset({"entity", "sync"})
_RETRY_FIRST_DELAY_SECONDS = 5.0
_RETRY_MAX_DELAY_SECONDS = 300.0
# Down this many attempts in a row (about five minutes) is an outage, not a blip: one ERROR, the rest WARNING.
_RETRY_ALERT_AT_ATTEMPT = 6

# What /health reports. Started consumers are read live through is_running();
# components still retrying or that failed outright are recorded here.
_started_consumers: list = []
_component_status: dict[str, dict] = {}
_retry_tasks: list[asyncio.Task] = []


async def _keep_trying(name: str, attempt, logger: logging.Logger, first_error: Exception) -> None:  # noqa: ANN001
    """Retry an optional component's start with backoff until it comes up.

    A broker or Redis hiccup at boot used to leave the code graph without its
    consumer (or reconciler) until the next restart, with nothing saying so.
    """
    attempts, delay = 1, _RETRY_FIRST_DELAY_SECONDS
    while True:
        await asyncio.sleep(delay)
        attempts += 1
        try:
            await attempt()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _component_status[name] = {"state": "retrying", "attempts": attempts, "error": type(e).__name__}
            logger.log(
                logging.ERROR if attempts == _RETRY_ALERT_AT_ATTEMPT else logging.WARNING,
                f"{name} failed to start (attempt {attempts}); retrying in "
                f"{min(delay * 2, _RETRY_MAX_DELAY_SECONDS):.0f}s: {error_text(e)}",
            )
            delay = min(delay * 2, _RETRY_MAX_DELAY_SECONDS)
            continue
        _component_status.pop(name, None)
        logger.info(f"{name} started after {attempts} attempts")
        return


def _start_retrying(name: str, attempt, logger: logging.Logger, error: Exception) -> None:  # noqa: ANN001
    # Set before the task first runs, so health never misses the failure.
    _component_status[name] = {"state": "retrying", "attempts": 1, "error": type(error).__name__}
    task = spawn_detached(_keep_trying(name, attempt, logger, error), name=f"retry_{name}")
    _retry_tasks.append(task)


def component_health() -> dict[str, dict]:
    """Each consumer and optional component, with whether health depends on it."""
    report: dict[str, dict] = {}
    for name, consumer in _started_consumers:
        try:
            running = bool(consumer.is_running())
        except Exception:
            running = False
        report[name] = {"state": "running" if running else "stopped",
                        "required": name in _REQUIRED_CONSUMERS}
    for name, component in _component_status.items():
        report[name] = {**component, "required": name in _REQUIRED_CONSUMERS}
    # Its own registry: the consumers' start clears ``_component_status``.
    resume = boot_resume_health()
    if resume is not None:
        report["boot_resume"] = {**resume, "required": False}
    return report


async def start_kafka_consumers(app_container: ConnectorAppContainer, graph_provider) -> list:
    """Start all message consumers at application level"""
    logger = app_container.logger()
    # The registry /health reads, so a consumer the retry starts later shows up.
    consumers = _started_consumers
    consumers.clear()
    _component_status.clear()
    broker_type = get_message_broker_type()

    try:
        # Create RetryManager for persistent failure retry tracking
        redis_config = await MessagingUtils._get_redis_config(app_container)
        retry_manager = MessagingFactory.create_retry_manager(logger, redis_config)
        await retry_manager.initialize()
        logger.info("RetryManager initialized for %s consumers", broker_type.value)

        # 1. Create Entity Consumer
        logger.info(f"Starting Entity Consumer (broker: {broker_type})...")
        entity_config = await MessagingUtils.create_entity_consumer_config(app_container)
        entity_consumer = MessagingFactory.create_consumer(
            broker_type=broker_type,
            logger=logger,
            config=entity_config,
            retry_manager=retry_manager
        )
        entity_message_handler = await KafkaUtils.create_entity_message_handler(app_container, graph_provider)
        await entity_consumer.start(entity_message_handler)
        consumers.append(("entity", entity_consumer))
        logger.info("Entity consumer started")

        # 2. Create Sync Consumer — unless another process owns sync execution, in
        # which case a consumer here would race them for every event.
        if sync_executor_enabled():
            logger.info(
                "Sync consumer not started: CONNECTOR_SYNC_MODE=external, "
                "sync events are consumed by another process"
            )
            logger.info(f"All {len(consumers)} consumers started successfully")
            return consumers

        logger.info(f"Starting Sync Consumer (broker: {broker_type})...")
        # uvicorn forks N workers sharing one HOSTNAME, so the default
        # consumer name is identical in all of them. Redis Streams keys the
        # pending-entries list by that name, so every worker would re-read its
        # other processes' in-flight sync events on boot. Left alone for a single worker,
        # where the name is already unique and stable across restarts.
        sync_client_id = (
            process_identity() if max_connector_workers() > 1 else executor_identity()
        )
        sync_config = await MessagingUtils.create_sync_consumer_config(
            app_container, client_id=sync_client_id
        )
        sync_consumer = MessagingFactory.create_consumer(
            broker_type=broker_type,
            logger=logger,
            config=sync_config,
            retry_manager=retry_manager
        )
        sync_message_handler = await KafkaUtils.create_sync_message_handler(app_container, graph_provider)
        await sync_consumer.start(sync_message_handler)
        consumers.append(("sync", sync_consumer))
        logger.info("Sync consumer started")

        # 3. Code Graph Consumer. Optional: its failure must not stop the
        # entity and sync consumers already running, and it keeps retrying.
        async def start_code_graph_consumer() -> None:
            logger.info(f"Starting Code Graph Consumer (broker: {broker_type})...")
            code_graph_config = await MessagingUtils.create_code_graph_consumer_config(
                app_container
            )
            code_graph_consumer = MessagingFactory.create_consumer(
                broker_type=broker_type,
                logger=logger,
                config=code_graph_config,
                retry_manager=retry_manager,
            )
            code_graph_message_handler = await KafkaUtils.create_code_graph_message_handler(
                app_container,
                graph_provider,
            )
            await code_graph_consumer.start(code_graph_message_handler)
            # The same list the container holds, so a late start is still
            # stopped at shutdown and shows in health.
            consumers.append(("code_graph", code_graph_consumer))
            logger.info("Code graph consumer started")

        try:
            await start_code_graph_consumer()
        except Exception as e:
            # Attempt 1 of the retry below, which writes the one ERROR if the outage lasts.
            logger.warning(f"Code graph consumer failed to start: {error_text(e)}", exc_info=True)
            _start_retrying("code_graph", start_code_graph_consumer, logger, e)

        logger.info(f"All {len(consumers)} consumers started successfully")
        return consumers

    except Exception as e:
        _component_status["message_consumers"] = {"state": "failed", "error": type(e).__name__}
        logger.error(f"Error starting consumers: {error_text(e)}")
        for name, consumer in consumers:
            try:
                await consumer.stop()
                logger.info(f"Stopped {name} consumer during cleanup")
            except Exception as cleanup_error:
                logger.error(f"Error stopping {name} consumer during cleanup: {error_text(cleanup_error)}")
        raise

async def stop_kafka_consumers(container: ConnectorAppContainer) -> None:
    """Stop all Kafka consumers"""

    logger = container.logger()
    for task in _retry_tasks:
        task.cancel()
    _retry_tasks.clear()
    consumers = getattr(container, 'kafka_consumers', [])
    for name, consumer in consumers:
        try:
            await consumer.stop()
            logger.info(f"{name.title()} message consumer stopped")
        except Exception as e:
            logger.error(f"Error stopping {name} consumer: {error_text(e)}")

    # Clear the consumers list
    if hasattr(container, 'kafka_consumers'):
        container.kafka_consumers = []

async def stop_messaging_producer(container: ConnectorAppContainer) -> None:
    """Stop the messaging producer"""
    logger = container.logger()

    try:
        # Get the messaging producer from container
        messaging_producer = getattr(container, 'messaging_producer', None)
        if messaging_producer:
            await messaging_producer.cleanup()
            logger.info("Messaging producer stopped successfully")
        else:
            logger.info("No messaging producer to stop")
    except Exception as e:
        logger.error(f"Error stopping messaging producer: {error_text(e)}")

async def shutdown_container_resources(container: ConnectorAppContainer) -> None:
    """Shutdown all container resources properly"""
    logger = container.logger()

    try:
        # A takeover waiter that wakes now would start a resume on a producer and a config service about to close.
        container.resume_closing = True  # no queued-start wake is spawned from here on
        try:
            await stop_sync_reaper(getattr(container, "sync_reaper_task", None))
        except Exception as e:
            logger.warning(f"Error stopping sync reaper at shutdown: {error_text(e)}")

        # Consumers first. An event admitted during the cancel window takes a
        # lease that coordinator.stop() then leaves un-renewed and un-signalled,
        # so the sync runs on blind and the connector is pinned SYNCING until the
        # TTL lapses. Stopping consumers first is what avoids that window.
        await stop_kafka_consumers(container)

        # Then the boot resume: its tasks are cancelled and joined, each licence still held is given back with one bounded
        # attempt (what is left is recovered by the takeover rule), and the claim store closes.
        # The stale repair's drain wakes too (detached: cancelling the repair loop does not end one already started): a wake
        # left running would keep publishing for minutes while the producer closes, and clear the flag of an event that never lands.
        takeovers = getattr(container, "resume_takeover_tasks", None)
        pending = [*(takeovers if isinstance(takeovers, set) else ()), *_REPAIR_WAKES]
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.wait(pending, timeout=10)
        # Cancel all running connector sync/reindex tasks so they can clean up
        # gracefully before the database and messaging connections are torn down
        try:
            coordinator = get_coordinator()
            if coordinator is not None:
                await coordinator.cancel_all()
        except Exception as e:
            logger.warning(f"Error cancelling sync tasks at shutdown: {error_text(e)}")

        try:
            # Each gives its lease back; the storage-release loop goes on with them after the restart.
            await connector_delete_task_manager.cancel_all()
        except Exception as e:
            logger.warning(f"Error cancelling connector deletes at shutdown: {type(e).__name__}")

        try:
            await reindex_task_manager.cancel_all()
        except Exception as e:
            logger.warning(f"Error cancelling reindex tasks at shutdown: {error_text(e)}")

        try:
            await code_edge_build_task_manager.cancel_all()
        except Exception as e:
            logger.warning(f"Error cancelling code edge build tasks at shutdown: {error_text(e)}")

        # cancel_all only waits for the sync tasks; a finalizer detached by a
        # second cancel is still writing IDLE, releasing its lease and
        # publishing. Closing Redis and the producer under it is what leaves
        # connectors SYNCING with a held lease after a restart.
        try:
            outstanding = await join_cleanup_tasks(timeout=30.0)
            if outstanding:
                logger.info("Waited on %d detached sync finalizer(s)", outstanding)
        except Exception as e:
            logger.warning(f"Error waiting for sync finalizers at shutdown: {error_text(e)}")

        # After the syncs: one that ends, cut short or not, starts the check of its connector's roles.
        try:
            from app.connectors.core.sync.role_checks import stop_role_checks

            await stop_role_checks()
        except Exception as e:
            error_class.log_failure(logger, "role_checks.stop_failed", e, level=logging.WARNING, include_error_text=False)

        # The claim closes after the syncs are cut short: what they stamp (the interruption's finish time) is on the store's clock,
        # which is only known while the store is open. Each licence still held is given back with one bounded attempt (what is left
        # is recovered by the takeover rule), then the store closes.
        resume_claim = getattr(container, "resume_claim", None)
        if resume_claim is not None:
            try:
                await asyncio.wait_for(resume_claim.close(), 15)
            except Exception as e:
                error_class.log_failure(logger, "resume_claim.close_failed", e, level=logging.WARNING, include_error_text=False)

        try:
            coordinator = get_coordinator()
            if coordinator is not None:
                await coordinator.stop()
        except Exception as e:
            logger.warning(f"Error stopping sync lease manager at shutdown: {error_text(e)}")

        code_edge_build_redis = vars(container).get("code_edge_build_redis")
        if code_edge_build_redis is not None:
            try:
                await code_edge_build_redis.aclose()
                container.code_edge_build_redis = None
            except Exception as e:
                logger.warning(f"Error closing code edge build Redis client: {error_text(e)}")

        # Stop messaging producer
        await stop_messaging_producer(container)

        # Stop startup services (token refresh)
        try:
            await startup_service.shutdown()
        except Exception as e:
            logger.warning(f"Error shutting down startup services: {error_text(e)}")

        try:
            from app.services.permissions.wiring import stop_scope_generation_follower

            await stop_scope_generation_follower()
        except Exception as e:
            error_class.log_failure(logger, "scope_generation.follower_stop_failed", e, include_error_text=False)

        # Close configuration service (stops Redis Pub/Sub subscription)
        try:
            config_service = container.config_service()
            await config_service.close()
        except Exception as e:
            logger.error(f"Error closing configuration service: {error_text(e)}")

        # After the syncs above were cancelled: an idle close would otherwise outlive the loop.
        try:
            await close_shared_fetcher()
        except Exception as e:
            logger.warning(f"Error closing the shared headless browser: {error_text(e)}")

        # Last, and the only place the shared pool is ever shut down — connector
        # cleanup() only drains its own lease, since other connectors share this.
        thread_pool = getattr(container, "connector_thread_pool", None)
        if thread_pool is not None:
            try:
                thread_pool.shutdown(wait=False)
            except Exception as e:
                logger.warning(f"Error shutting down connector thread pool: {error_text(e)}")

        logger.info("All container resources shut down successfully")

    except Exception as e:
        logger.error(f"Error during container resource shutdown: {error_text(e)}")

async def refresh_connector_metrics(graph_provider, logger, interval_s: int = 60) -> None:
    """Periodically refresh the connector_active gauge; best-effort, never fatal."""
    while True:
        try:
            # Counted in the database: a tenant can have thousands of collection
            # Apps, and reading every App here stalled the event loop for seconds.
            # A count of every org's Apps; PostgreSQL counts them org by org only under a system context.
            with system("connector_metrics"):
                counts = await graph_provider.count_active_apps_by_type()
            platform_events.emit("connector.inventory.counted", active_by_type=counts)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            error_class.log_failure(logger, "connector_metrics.refresh_failed", e, level=logging.WARNING, include_error_text=False)
        await asyncio.sleep(interval_s)


#: Seconds between attempts to build the writer; the last one repeats.
_WRITER_PAUSES = (2, 5, 15, 30, 60)


async def start_custom_source_writer(app: FastAPI, data_store: GraphDataStore, config_service: object, logger: logging.Logger) -> None:
    """Build the process's one writer of custom sources. Without it their write routes answer 503, so a build that fails
    is tried again until it works or the service stops."""
    if await _build_custom_source_writer(app, data_store, config_service, logger):
        return

    async def again() -> None:
        for attempt in itertools.count():
            await asyncio.sleep(_WRITER_PAUSES[min(attempt, len(_WRITER_PAUSES) - 1)])
            if await _build_custom_source_writer(app, data_store, config_service, logger):
                logger.info("Custom sources take pushes: the writer was built")
                return

    app.state.custom_source_writer_retry = spawn_detached(again(), name="custom_source_writer_retry")


async def _build_custom_source_writer(
    app: FastAPI, data_store: GraphDataStore, config_service: object, logger: logging.Logger,
) -> bool:
    processor = None
    try:
        from app.connectors.sources.custom_source.content import Content
        from app.connectors.sources.custom_source.doors import open_soon
        from app.connectors.sources.custom_source.push_addresses import asker
        from app.connectors.sources.custom_source.upload_storage import UploadStorage
        from app.connectors.sources.custom_source.writer import Writer
        from app.services.cache.invalidation_hooks import (
            notify_connector_permissions_changed,
        )
        from app.services.graph_db.ingest_rows import ingest_rows_for

        # One processor for all orgs: every write names its own.
        processor = get_data_entities_processor_cls()(logger, data_store, config_service)
        await processor.initialize(org_agnostic=True)
        rows = ingest_rows_for(data_store.graph_provider)
        # ArangoDB makes the row collections here; elsewhere the graph store's schema has them.
        if ensure_schema := getattr(rows, "ensure_schema", None):
            await ensure_schema()

        async def drop_access(org_id: str, connector_id: str) -> None:
            await notify_connector_permissions_changed(connector_id, org_id, at_once=True)

        content = Content(data_store, rows, UploadStorage(config_service, logger), config_service)
        app.state.custom_source_writer = Writer(
            processor, content, drop_access, asker(config_service), open_people=functools.partial(open_soon, data_store, config_service),
        )
        app.state.custom_source_processor = processor
    except asyncio.CancelledError:  # the service stops: nobody else knows this processor yet
        await _close_custom_source_producer(processor, logger)
        raise
    except Exception as e:
        logger.error(f"Custom sources take no pushes: the writer could not be built: {error_text(e)}")
        await _close_custom_source_producer(processor, logger)
        return False
    return True


async def stop_custom_source_writer(app: FastAPI, logger: logging.Logger) -> None:
    if retry := getattr(app.state, "custom_source_writer_retry", None):
        retry.cancel()
        await asyncio.gather(retry, return_exceptions=True)
        app.state.custom_source_writer_retry = None
    app.state.custom_source_writer = None
    await _close_custom_source_producer(getattr(app.state, "custom_source_processor", None), logger)


async def _close_custom_source_producer(processor: object, logger: logging.Logger) -> None:
    if getattr(processor, "messaging_producer", None) is None:
        return
    try:
        await processor.messaging_producer.cleanup()
    except Exception as e:
        logger.warning(f"Error closing the custom source producer: {error_text(e)}")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Lifespan context manager for FastAPI"""
    mark_process_non_dumpable()
    install_log_redaction()
    # What the imports built (about a million objects) lives as long as the process: no gen-2 collection walks it again. Each
    # walk held the GIL, and with it this loop, for about half a second, more than once a minute in a large sync. Frozen
    # before anything starts, so no work in flight (a token refresh holding a credential in a cycle) is kept for good.
    _ = freeze_startup_heap(HarnessLog(logging.getLogger(__name__)))
    # Initialize container
    app_container = await get_initialized_container()
    # What the container and its stores built lives as long as the imports: frozen too, before the next await. The container
    # has scheduled its background tasks (knowledge hub listing, plan keeper, departments), and none has run yet.
    _ = freeze_startup_heap(HarnessLog(logging.getLogger(__name__)))
    app.container = app_container  # type: ignore

    app.state.config_service = app_container.config_service()
    await configure_envelope(app.state.config_service)
    # Skill files live in blob storage (graph_store.py); every service that reads or writes skills needs this.
    from app.agents.agent_loop.skills.resource_blobs import (
        StorageSkillResourceBlobs,
        configure_skill_resource_blobs,
    )

    configure_skill_resource_blobs(StorageSkillResourceBlobs(app.state.config_service, app_container.logger()))
    from app.modules.indexing.replay_set import check_main_redis_eviction_policy

    await check_main_redis_eviction_policy(app.state.config_service, app_container.logger(), "connectors")

    # Resolve data_store first - this internally resolves graph_provider
    data_store = await app_container.data_store()
    app.state.graph_provider = data_store.graph_provider

    # Initialize connector registry
    # Use the already-resolved graph_provider from data_store to avoid coroutine reuse
    logger = app_container.logger()
    graph_provider = data_store.graph_provider

    # Sync completion and KB deletes happen here; both drop the query service's
    # cached accessible-record maps.
    try:
        from app.services.cache.accessible_records_cache import AccessibleRecordsCache
        from app.services.cache.invalidation_hooks import (
            init_accessible_records_invalidator,
        )
        accessible_records_cache = await AccessibleRecordsCache.create(
            logger, app_container.config_service()
        )
        app.state.accessible_records_cache = accessible_records_cache
        init_accessible_records_invalidator(logger, accessible_records_cache, graph_provider)
    except Exception as e:
        logger.warning(f"Failed to register accessible-records invalidator: {error_text(e)}")

    from app.services.permissions.wiring import register_viewer_scope_version

    await register_viewer_scope_version(app_container.config_service(), logger)
    from app.services.permissions.wiring import register_permission_epochs

    await register_permission_epochs(app_container.config_service(), logger)
    from app.services.permissions.wiring import register_scope_generation

    await register_scope_generation(app_container.config_service(), logger)

    await plugin_host.start(config_service=app_container.config_service(), logger=logger)

    # The count reads every org's Apps: only worth it while something listens for it.
    if platform_events.has_listeners("connector.inventory.counted"):
        app.state.connector_metrics_task = spawn_detached(
            refresh_connector_metrics(graph_provider, logger, interval_s=60*5), name="connector_metrics_refresh"
        )

    # Counting records reads every connector of the orgs it covers: started only while something listens, and
    # RECORDS_SNAPSHOT_INTERVAL_SECONDS=0 turns it off.
    records_snapshot_interval = interval_seconds()
    if records_snapshot_interval and platform_events.has_listeners(RECORDS_SNAPSHOT_EVENT):
        app.state.records_snapshot_task = spawn_detached(
            run_records_snapshot(RecordsSnapshot(graph_provider, logger), logger, records_snapshot_interval),
            name="records_snapshot",
        )

    # Every connector's blocking vendor-SDK calls run here, each through a capped
    # lease. Created before _post_startup so resume_sync_services and the event
    # service both find it already on the container.
    app_container.connector_thread_pool = get_shared_connector_thread_pool()
    logger.info(
        "Shared connector thread pool ready (max_workers=%d)",
        app_container.connector_thread_pool.max_workers,
    )

    # Before the refresh services: their first scan starts in the background right away, and a
    # personal action's OAuth endpoints come only from this registry.
    # In a thread, as in the query service: it imports every toolset's module, and the background tasks the container
    # started have store queries in flight on this loop.
    logger.info("Initializing in-memory toolset registry...")
    toolset_registry = get_toolset_registry()
    await asyncio.to_thread(toolset_registry.auto_discover_toolsets)
    app.state.toolset_registry = toolset_registry
    logger.info(f"Loaded {len(toolset_registry.list_toolsets())} toolsets in memory")

    # Start token refresh service at app startup (database-agnostic)
    try:
        await startup_service.initialize(
            app_container.config_service(),
            graph_provider,
            **get_startup_extra_kwargs(app_container),
        )
        logger.info("Startup services initialized successfully")
    except Exception as e:
        logger.warning(f"Startup token refresh service failed to initialize: {error_text(e)}")

    # Initialize connector registry - pass already-resolved graph_provider
    registry = await initialize_connector_registry(app_container)
    app.state.connector_registry = registry
    logger.info("Connector registry initialized and synchronized with database")

    # Initialize MCP server catalog registry (in-memory, mirrors the toolset registry)
    logger.info("Initializing in-memory MCP server registry...")
    mcp_registry = get_mcp_registry()
    mcp_registry.auto_discover_templates()
    app.state.mcp_registry = mcp_registry
    logger.info(f"Loaded {len(mcp_registry.list_templates())} MCP server templates in memory")

    # Initialize OAuth config registry (completely independent, no connector registry needed)
    # Note: OAuth registry is populated when connectors are registered above
    oauth_registry = get_oauth_config_registry()
    app.state.oauth_config_registry = oauth_registry
    logger.info("OAuth config registry initialized")

    # Needs the connectors' OAuth registrations, so it runs after the registry is built.
    try:
        from app.migrations.connector_oauth_toolset_fields_migration import (
            run_connector_oauth_toolset_fields_repair,
        )

        repair_result = await run_connector_oauth_toolset_fields_repair(
            app_container.config_service(), oauth_registry, logger, graph_provider
        )
        if not repair_result.get("skipped"):
            logger.info(
                "Connector OAuth app repair: %s app(s) repaired, %s failure(s)",
                repair_result.get("apps_repaired", 0),
                repair_result.get("failures", 0),
            )
    except Exception as e:
        logger.error(f"Connector OAuth app repair failed: {error_text(e)}", exc_info=True)

    # Before anything reads it: keys that released builds wrote as plaintext are encrypted once, in place (compare-and-set),
    # and refused as plaintext from then on. A failure leaves the key untouched and the flag unset, so the next start retries.
    try:
        from app.config.legacy_plaintext import reencrypt_legacy_plaintext_keys

        reencrypted = await reencrypt_legacy_plaintext_keys(app_container.config_service(), logger)
        if reencrypted.get("reencrypted"):
            logger.warning("Re-encrypted %s legacy plaintext configuration key(s)", reencrypted["reencrypted"])
    except Exception as e:
        logger.error(f"Legacy plaintext re-encryption failed; the key was left as it is: {error_text(e)}", exc_info=True)

    # Before syncs resume: S3 and MinIO no longer read the created filter, so a saved one must move first.
    try:
        from app.migrations.s3_created_date_filter_migration import (
            run_s3_created_date_filter_migration,
        )

        await run_s3_created_date_filter_migration(
            app_container.config_service(), graph_provider, logger
        )
    except Exception as e:
        logger.error(f"S3 created date filter migration failed: {error_text(e)}", exc_info=True)

    # Before syncs resume, at every start: bucket groups written without the console-link flag (by a build from before it) get it.
    try:
        from app.migrations.bucket_group_link_migration import (
            run_bucket_group_link_migration,
        )

        await run_bucket_group_link_migration(graph_provider, logger)
    except Exception as e:
        error_class.log_failure(logger, "bucket_group_link_migration.failed", e, step="start", include_error_text=False)

    # Before syncs resume: GitHub, GitHub Teams, Box and SharePoint Online read their saved filters strictly, and read them leniently in the last release (v1.3.0),
    # so a row that read ignored would stop their runs. Such a row moves to `legacyIgnoredFilters` (a date the old read kept stays active as that read had it)
    # and a null row is dropped; on GitHub and GitHub Teams a pin or Include row is left and logged by connector id and key, and its run stops until the row is changed.
    try:
        from app.migrations.strict_filter_rows_migration import (
            run_strict_filter_rows_migration,
        )

        await run_strict_filter_rows_migration(app_container.config_service(), graph_provider, logger)
    except Exception as e:
        logger.error(f"Strict filter rows migration failed: {e}", exc_info=True)

    # Before syncs resume: earlier Nextcloud syncs linked whoever had the Nextcloud profile email to the app.
    try:
        from app.migrations.nextcloud_user_app_edges_migration import (
            run_nextcloud_user_app_edges_migration,
        )

        await run_nextcloud_user_app_edges_migration(graph_provider, app_container.config_service(), logger)
    except Exception as e:
        logger.error(f"Nextcloud user-app edges migration failed: {error_text(e)}", exc_info=True)

    # Before syncs resume: earlier syncs linked the creator of a Gmail/Drive Workspace or Dropbox team connector to the admin account its credentials act as.
    try:
        from app.migrations.workspace_admin_link_migration import (
            run_workspace_admin_link_migration,
        )

        await run_workspace_admin_link_migration(graph_provider, app_container.config_service(), logger)
    except Exception as e:
        logger.error(f"Workspace admin link migration failed: {error_text(e)}", exc_info=True)

    # Before any connector reads its settings, so none crawls with a value the form doesn't show.
    try:
        from app.migrations.web_browser_identity_migration import (
            run_web_browser_identity_backfill,
        )

        backfill_result = await run_web_browser_identity_backfill(app_container, graph_provider, logger)
        if not backfill_result.get("skipped"):
            logger.info(
                "Web connector identity backfill: %s connector(s) updated, %s failure(s)",
                backfill_result.get("connectors_updated", 0),
                backfill_result.get("failures", 0),
            )
    except Exception as e:
        logger.error(f"Web connector identity backfill failed: {error_text(e)}", exc_info=True)

    # Before the local-repo routes and syncs: a push into the new store first would hide the mirrors still in the old one.
    try:
        from app.connectors.sources.local_repo.store import migrate_legacy_store

        await asyncio.to_thread(migrate_legacy_store, logger)
    except Exception as e:
        logger.error(f"Local repository store move failed: {error_text(e)}", exc_info=True)

    try:
        from app.services.janitor.temp_dirs import startup_temp_sweep

        await startup_temp_sweep(app_container, logger)
    except Exception as e:
        logger.error(f"Temp sweep at startup failed: {error_text(e)}", exc_info=True)

    if not document_conversion_available():
        # Without this line a missing converter only showed up as bare 500s on PPTX/DOC previews.
        logger.warning(
            "Document conversion is unavailable: soffice (LibreOffice) is not on PATH, "
            "so PPT/PPTX and DOC previews will offer a download instead"
        )

    logger.debug("Starting application")

    # Start messaging producer first
    try:
        await start_messaging_producer(app_container)
        startup_service.set_messaging_producer(app_container.messaging_producer)
        logger.info("Messaging producer started successfully")
    except Exception as e:
        logger.error(f"Failed to start messaging producer: {error_text(e)}")
        raise

    await start_custom_source_writer(app, data_store, app_container.config_service(), logger)

    # Resume sync services and start Kafka consumers off the startup critical
    # path. Both steps make blocking calls (per-connector init, Kafka group
    # join) that can take tens of seconds; running them here would keep the
    # HTTP server from binding and fail the container-level /health probe.
    # We run them in a single background task to preserve the ordering
    # contract: connectors_map must be populated before the sync consumer
    # begins processing events.
    async def _post_startup() -> None:
        # Before anything can spawn a sync, and before the sweep — which needs
        # leases to tell a live sync from a stale status.
        try:
            await initialize_sync_coordinator(app_container, logger)
        except Exception as e:
            # Without a coordinator nothing below can run safely, consumers
            # included. This is a background task, so raising only hid it: the
            # service kept answering /health 200 while consuming nothing.
            logger.critical(f"Sync coordinator init failed: {error_text(e)}", exc_info=True)
            # /health shows this to callers; the cause is in the log line above.
            app.state.startup_error = "sync coordinator init failed"
            return

        # A resumed sync writes SYNCING as its first act, and this sweep must
        # not clobber that write.
        await _sweep_stale_state(app_container, graph_provider, logger)
        # The sweep above runs once; with other processes it cannot see, a sync whose process dies later is caught here.
        if connector_processes(max_connector_workers()) > 1 or sync_executor_enabled():
            app.state.stale_sync_repair_task = spawn_detached(
                repair_stale_syncs_forever(graph_provider, logger), name="stale_sync_repair",
            )

        # Whatever must be ready before a sync or a consumer runs (registered at import time).
        try:
            await run_before_consumers("connectors", app_container)
        except Exception as e:
            # As for the coordinator above: raising here would leave /health at 200 with nothing consumed.
            error_class.log_failure(logger, "connectors.before_consumers.failed", e, level=logging.CRITICAL)
            app.state.startup_error = "a step before the consumers failed"
            return

        # Refreshes OAuth tokens, so it has to land before connector init() runs
        # against credentials that expired during downtime.
        try:
            await pre_sync_hook(app_container, logger)
        except Exception as e:
            logger.error(f"pre_sync_hook failed: {error_text(e)}", exc_info=True)

        await _start_services_after_resume(app_container, graph_provider, data_store, logger)

        # Before the longer steps below: it decides who can open what a connector that does not sync has stored.
        try:
            from app.migrations.gitlab_item_keys_migration import (
                run_gitlab_item_keys_at_startup,
            )

            app.state.gitlab_item_keys_task = spawn_detached(
                run_gitlab_item_keys_at_startup(
                    graph_provider, data_store, app_container.config_service(), logger,
                    redis_config=await MessagingUtils._get_redis_config(app_container),
                ),
                name="gitlab_item_keys",
            )
        except Exception as e:
            error_class.log_failure(logger, "migration.gitlab_item_keys.failed", e, include_error_text=False)

        # Linear's "No priority" is stored as no value from this release on; the tickets stored before hold UNKNOWN.
        try:
            from app.migrations.linear_no_priority_migration import (
                run_linear_no_priority_rewrite_at_startup,
            )

            app.state.linear_no_priority_task = spawn_detached(
                run_linear_no_priority_rewrite_at_startup(graph_provider, app_container.config_service(), logger),
                name="linear_no_priority",
            )
        except Exception as e:
            error_class.log_failure(logger, "migration.linear_no_priority.failed", e, include_error_text=False)

        # After the drain: once a licence key is entered, it queues the full sync that lifts each limited connector;
        # when the licence lapses, it limits the connectors that copy access.
        from app.connectors.core.sync.licence_lift import watch_licence

        app.state.licence_watch_task = spawn_detached(
            watch_licence(app_container.config_service(), graph_provider, logger, data_store=data_store),
            name="licence_watch",
        )

        # After the consumers, so the reconciler shares the event service (and
        # its lock client and task manager) the code-graph consumer created.
        async def start_reconciler() -> None:
            code_graph_event_service = await KafkaUtils.create_code_graph_event_service(
                app_container, graph_provider
            )
            app.state.code_edge_build_reconcile_task = spawn_detached(
                reconcile_forever(graph_provider, code_graph_event_service, logger),
                name="code_edge_build_reconcile",
            )
            logger.info("Code edge build reconciler started")

        try:
            from app.connectors.core.sync.first_sync_watch import (
                watch_first_syncs_forever,
            )

            app.state.first_sync_watch_task = spawn_detached(
                watch_first_syncs_forever(graph_provider, app_container.connector_notification_service(), logger),
                name="first_sync_watch",
            )
        except Exception as e:
            # Only the "is ready" notice depends on it; the steps below must still run.
            logger.error(f"Failed to start the first-sync watch: {e}", exc_info=True)

        from app.connectors.core.sync.role_checks import (
            check_unchecked_connectors_forever,
        )

        app.state.role_checks_task = spawn_detached(
            check_unchecked_connectors_forever(graph_provider, logger), name="role_checks",
        )

        try:
            await start_reconciler()
        except Exception as e:
            # Attempt 1 of the retry below, which writes the one ERROR if the outage lasts.
            logger.warning(f"Failed to start code edge build reconciler: {error_text(e)}", exc_info=True)
            _start_retrying("code_edge_reconciler", start_reconciler, logger, e)

        # Last: a large install takes a while, and lookups fall back meanwhile.
        try:
            from app.migrations.code_block_name_folded_migration import (
                run_code_block_name_folded_backfill,
            )

            await run_code_block_name_folded_backfill(
                app_container.config_service(), graph_provider, logger
            )
        except Exception as e:
            logger.error(f"Code block nameFolded backfill failed: {error_text(e)}", exc_info=True)

        # A path is looked up within its connector and repo once this has run; meanwhile across the org, as before.
        try:
            from app.migrations.code_path_scope_migration import (
                run_code_path_scope_backfill,
            )

            await run_code_path_scope_backfill(graph_provider, logger)
        except Exception as e:
            error_class.log_failure(logger, "code_path_scope.backfill.failed", e, include_error_text=False)

        # After nameFolded: re-indexes repos whose blocks predate this code
        # graph version, once per version.
        try:
            from app.migrations.code_graph_backfill import run_code_graph_backfill

            await run_code_graph_backfill(
                app_container.config_service(), graph_provider, app_container.kafka_service(), logger,
            )
        except Exception as e:
            logger.error(f"Code graph backfill failed: {error_text(e)}", exc_info=True)

        # After the consumers: the reindex events it sends are handled by this service.
        try:
            from uuid import uuid4

            from app.migrations.file_type_requeue.migration import (
                LEASE_KEY,
                LEASE_TTL_SECONDS,
                run_file_type_requeue,
            )
            from app.modules.indexing.vector_membership_backfill import (
                VectorMembershipBackfillLeaderLock,
            )

            requeue_lock = VectorMembershipBackfillLeaderLock(
                logger, await MessagingUtils._get_redis_config(app_container), f"file_type_requeue:{uuid4().hex}",
                ttl_seconds=LEASE_TTL_SECONDS, key=LEASE_KEY,
            )
            try:
                await run_file_type_requeue(
                    app_container.config_service(), graph_provider, app_container.kafka_service(), logger,
                    lock=requeue_lock,
                )
            finally:
                await requeue_lock.close()
        except Exception as e:
            logger.error(f"File-type re-queue failed: {error_text(e)}", exc_info=True)

        # The second pass (generated code a connector now indexes symbols-only): once now, then every few minutes, so turning
        # "Index Generated Code" on reaches the files stored as generated-skipped without a restart.
        try:
            app.state.generated_code_requeue_task = spawn_detached(
                _requeue_generated_code_forever(app_container, graph_provider, logger), name="generated_code_requeue",
            )
        except Exception as e:
            error_class.log_failure(logger, "generated_code_requeue.start_failed", e, include_error_text=False)

        try:
            from app.migrations.gitlab_system_notes_requeue import (
                run_gitlab_system_notes_requeue_at_startup,
            )

            await run_gitlab_system_notes_requeue_at_startup(
                app_container.config_service(), graph_provider, app_container.kafka_service(), logger,
                redis_config=await MessagingUtils._get_redis_config(app_container),
            )
        except Exception as e:
            error_class.log_failure(logger, "migration.gitlab_system_notes_requeue.failed", e, include_error_text=False)

    post_startup_task = spawn_detached(_post_startup(), name="connector_post_startup")
    app_container.post_startup_task = post_startup_task

    # Needs the producer started above; a Redis lease keeps it to one replica.
    from app.connectors.services.trash_purge import run_trash_purge_loop
    app.state.trash_purge_task = spawn_detached(
        run_trash_purge_loop(app_container, graph_provider), name="trash_purge"
    )
    # Retries the storage release of connector/KB deletes that did not finish it.
    from app.connectors.services.storage_release import run_storage_release_loop
    async def _org_config_service(org_id: str) -> ConfigurationService:
        # The store connectors read their credentials from, so a release deletes them there.
        config_service, _ = await scope_org_resources(app_container, data_store, org_id)
        return config_service

    app.state.storage_release_task = spawn_detached(
        run_storage_release_loop(
            app_container, graph_provider, config_service_for=_org_config_service,
        ),
        name="storage_release",
    )

    # Sweeps what indexing still writes for a connector after its delete.
    from app.connectors.services.late_write_sweep import run_late_write_sweep_loop
    app.state.late_write_sweep_task = spawn_detached(
        run_late_write_sweep_loop(app_container, graph_provider, config_service_for=_org_config_service), name="late_write_sweep",
    )
    # Keeps the graph's deletion log to its retention; a Redis lease keeps it to one replica.
    from app.connectors.services.deletion_log_trim import run_deletion_log_trim_loop
    app.state.deletion_log_trim_task = spawn_detached(
        run_deletion_log_trim_loop(app_container, graph_provider), name="deletion_log_trim",
    )

    # Here, not in indexing: it publishes re-index events on this service's producer.
    from app.connectors.services.stored_content_heal import run_stored_content_heal_loop
    app.state.stored_content_heal_task = spawn_detached(
        run_stored_content_heal_loop(app_container, graph_provider), name="stored_content_heal"
    )
    # Moves pre-hierarchical records/<vrid> copies into the hierarchy; one replica leads.
    from app.connectors.services.flat_storage_migration import (
        run_flat_storage_migration,
    )

    app.state.flat_storage_migration_task = spawn_detached(
        run_flat_storage_migration(app_container, graph_provider), name="flat_storage_migration",
    )
    # Skill files still held inline in the graph move to blob storage; one replica leads.
    from app.migrations.skill_resources_blob_migration import (
        run_skill_resources_blob_migration_loop,
    )

    app.state.skill_resources_blob_migration_task = spawn_detached(
        run_skill_resources_blob_migration_loop(app_container, graph_provider),
        name="skill_resources_blob_migration",
    )
    # Finishes the cross-connector link work a save left owed, and stores the link keys of records saved before
    # them; one replica leads.
    from app.connectors.core.base.data_processor.link_jobs import (
        run_link_reconcile_loop,
    )
    app.state.link_reconcile_task = spawn_detached(
        run_link_reconcile_loop(app_container, graph_provider), name="link_reconcile",
    )
    from app.services.janitor.registry import start_janitor
    app.state.janitor_task = start_janitor(app_container, graph_provider)

    # PostgreSQL graph: project the change log into the typed graph, restamp, and take each connector to enforce. One service runs it (this one, the owner of graph writes).
    app.state.kg_worker = None
    try:
        from app.services.graph_db.postgres.kg.worker import (
            start_for as start_kg_worker,
        )

        app.state.kg_worker = start_kg_worker(graph_provider, logger)
    except ValueError:          # a setting the worker cannot run with (the message names it, e.g. PG_KG_PROJECT=0): refuse to start rather than serve a knowledge hub that never lists
        raise
    except Exception as e:      # the service runs without it: reads stay on the walk, and the change log is drained at the next start
        logger.error(f"Failed to start the kg worker: {error_text(e)}", exc_info=True)

    # NOTE: ToolsetTokenRefreshService.start() already performs an initial refresh scan.
    # Avoid triggering another startup scan here to prevent duplicate scheduling attempts.

    # Syncs, indexing's content fetches and /health share this one loop. A
    # stall warns after 1s and logs the blocking stack after 2s (the
    # INDEXING_LOOP_* settings, as on the indexing worker loop).
    loop_lag_monitor = loop_lag_monitor_from_env(logger, "connector-main")
    if loop_lag_monitor is not None:
        loop_lag_monitor.start()

    # Clear what a crash left in the Local Repository store (half-built generations, staged objects no row names) and restart builds that were cut
    # off. In the background, off the loop, a slice of the store at a time (it resumes where the last slice stopped), once at start and then again
    # sooner when repositories were left over and later when the whole store was visited. It never delays the service.
    async def _local_repo_janitor() -> None:
        from app.connectors.sources.local_repo import store as local_repo_store

        first = True
        while True:
            try:
                done = await asyncio.to_thread(local_repo_store.janitor_all, None, None, revalidate=first)
                first = bool(done.get("unvalidated"))  # a start-up revalidation that could not run is asked for again
                logger.info("Local Repository janitor: %s", done)
                pause = 60 if done.get("stopped") else 900
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error_class.log_failure(logger, "local_repo.janitor_failed", exc, include_error_text=False, level=logging.WARNING)
                pause = 900
            await asyncio.sleep(pause)

    app.state.local_repo_janitor = spawn_detached(_local_repo_janitor(), name="local-repo-janitor")

    # A knowledge hub page decodes and drops thousands of rows: young collections at every 10,000 allocations instead of 700, as the query
    # service, so fewer of them promote a page's rows to the older generations.
    gc.set_threshold(10_000, 10, 10)

    try:
        yield
    finally:
        # Also on cancellation: the monitor's task is detached and its watchdog is a thread.
        if loop_lag_monitor is not None:
            loop_lag_monitor.stop()
        app.state.local_repo_janitor.cancel()

    # Ensure background startup work has settled before tearing things down.
    if not post_startup_task.done():
        post_startup_task.cancel()
        try:
            await post_startup_task
        except (asyncio.CancelledError, Exception):
            pass
    logger.info("Shut down application started")
    kg_worker = getattr(app.state, "kg_worker", None)
    if kg_worker is not None:
        try:
            await kg_worker.stop()
        except Exception as e:
            logger.warning(f"Error stopping the kg worker at shutdown: {error_text(e)}")
    # The code-edge reconciler stops before the task managers drain, so its
    # sweep cannot start a build into the unwind.
    for task_name in (
        "connector_metrics_task", "records_snapshot_task", "trash_purge_task", "storage_release_task", "link_reconcile_task",
        "late_write_sweep_task", "deletion_log_trim_task", "stored_content_heal_task", "code_edge_build_reconcile_task",
        "flat_storage_migration_task", "skill_resources_blob_migration_task",
        "stale_sync_repair_task", "licence_watch_task", "janitor_task", "first_sync_watch_task", "linear_no_priority_task",
        # generated_code_requeue_task is detached: cancelling the start-up task does not stop it, and it publishes events
        "generated_code_requeue_task", "role_checks_task", "gitlab_item_keys_task",
    ):
        task = getattr(app.state, task_name, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
    await plugin_host.stop()
    try:
        accessible_records_cache = getattr(app.state, "accessible_records_cache", None)
        if accessible_records_cache is not None:
            await accessible_records_cache.close()
            logger.info("Accessible-records cache closed")
    except Exception as e:
        logger.error(f"Error closing accessible-records cache: {error_text(e)}")
    from app.harness.mcp_hub.hub import process_mcp_hub

    try:
        await process_mcp_hub.aclose()
    except Exception as e:
        logger.error(f"Error closing pooled MCP sessions: {type(e).__name__}")
    try:
        from app.connectors.sources.localKB.push import api as kb_push_api

        await kb_push_api.close_runtime(app)
    except Exception as e:
        logger.warning(f"Error stopping the knowledge-base push runtime at shutdown: {error_text(e)}")
    await stop_custom_source_writer(app, logger)
    # Shutdown all container resources
    try:
        await shutdown_container_resources(app_container)
    except Exception as e:
        logger.error(f"Error during application shutdown: {error_text(e)}")


# Create FastAPI app with lifespan
_app_dependencies = [Depends(get_initialized_container)]
if ensure_org_context is not None:
    _app_dependencies.append(Depends(ensure_org_context))

def _boot_store(app: FastAPI) -> object | None:
    container = getattr(app, "container", None)
    return container.key_value_store() if container is not None else None


app = FastAPI(
    title="Connectors Sync Service",
    description="Service for syncing content from connectors to GraphDB",
    version="1.0.0",
    lifespan=boot_guard("connectors", lifespan, _boot_store, logging.getLogger("connectors.boot")),
    dependencies=_app_dependencies,
    exception_handlers={RequestValidationError: input_free_422},
)
configure_app(app, "connectors")

# List of paths to exclude from authentication (public endpoints)
# All other paths will require authentication by default. Each entry must be a path a route
# serves (tests/unit/test_auth_exempt_paths_have_routes.py).
EXCLUDE_PATHS = [
    "/health",          # Basic health check endpoint
    "/health/graph-db", # Graph DB connectivity probe (called by Node.js health route)
    "/health/vector-db", # Vector DB connectivity probe (called by Node.js health route)
    # Connect links from an email: the link token is the credential (user_access_router).
    "/api/v1/connectors/user-access/link/info",
    "/api/v1/connectors/user-access/link/authorize",
    "/api/v1/connectors/user-access/link/complete",
    "/api/v1/connectors/user-access/link/opt-out",
]

authenticate_requests = install_service_auth(app, EXCLUDE_PATHS)


# Trace context and the request line — outside auth, so both see every request.
install_request_logging(app)
# Plug-ins (app.plugins_manifest) add their request middleware here; started and stopped in lifespan.
plugin_host = load_plugins("connector_service")
plugin_host.install(app)


@app.get("/health")
async def health_check() -> JSONResponse:
    """Basic health check endpoint"""
    startup_error = getattr(app.state, "startup_error", None)
    if startup_error:
        return JSONResponse(
            status_code=503,
            content={
                "status": "fail",
                "error": startup_error,
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )
    try:
        components = component_health()
        down = [name for name, c in components.items() if c["state"] != "running"]
        required_down = [name for name in down if components[name]["required"]
                         or name == "message_consumers"]
        overall = "fail" if required_down else ("degraded" if down else "healthy")
        return JSONResponse(
            # Degraded stays 200: an optional component missing is not a reason
            # for an orchestrator to restart a service that is still syncing.
            status_code=503 if required_down else 200,
            content={
                "status": overall,
                "documentConversion": "available" if document_conversion_available() else "unavailable",
                "components": components,
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )
    except Exception:
        logging.getLogger(__name__).error("Health check failed", exc_info=True)
        return JSONResponse(
            status_code=500,
            content={
                "status": "fail",
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )


PG_PROBE_TIMEOUT_SEC = 3.0


@app.get("/health/graph-db")
async def graph_db_health_check(request: Request) -> JSONResponse:
    """Probe the configured graph database using the same driver the app uses.

    Handles both ArangoDB and Neo4j so that the Node.js health endpoint can
    delegate the graph-DB check here for both database types instead of
    performing its own probes (which fail for managed deployments like Neo4j
    Aura that don't expose HTTP discovery ports 7474/7473).
    """
    data_store = os.getenv("DATA_STORE", "arangodb").lower()

    # ── ArangoDB ──────────────────────────────────────────────────────────────
    if data_store == "arangodb":
        try:
            container = request.app.container  # type: ignore[attr-defined]
            config_service = container.config_service()
            arangodb_config = await config_service.get_config(
                config_node_constants.ARANGODB.value
            )
            from app.health.health import arango_server_version

            client = await container.arango_client()
            # python-arango is synchronous; offload so the event loop stays free.
            await asyncio.to_thread(arango_server_version, client, arangodb_config)

            return JSONResponse(
                status_code=200,
                content={"status": "healthy", "timestamp": get_epoch_timestamp_in_ms()},
            )
        except Exception:
            request.app.container.logger().error("ArangoDB health check failed", exc_info=True)
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "error": "ArangoDB health check failed",
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )

    # ── Neo4j ─────────────────────────────────────────────────────────────────
    # One RETURN 1 on the driver already open. execute_query can connect and
    # rebuild that driver; a 3s wait_for cancelled mid-handshake would leave
    # the new driver installed. A fresh Bolt handshake can also take longer
    # than Node's 5s budget while Neo4j is still up.
    if data_store == "neo4j":
        from neo4j.exceptions import AuthError, ServiceUnavailable

        # Under Node's 5s graph timeout, which is also the Helm probe budget.
        # Acquisition is shorter than the wait so an idle-connection RESET
        # fails inside the driver and releases the pool slot. wait_for
        # cancelling that RESET would leave the slot checked out.
        neo4j_probe_timeout_sec = 3.0
        neo4j_acquire_timeout_sec = 2.0

        try:
            graph_provider = getattr(request.app.state, "graph_provider", None)
            if graph_provider is None:
                container = request.app.container  # type: ignore[attr-defined]
                graph_provider = await container.graph_provider()

            client = getattr(graph_provider, "client", None)
            driver = getattr(client, "driver", None) if client is not None else None
            if driver is None:
                request.app.container.logger().error(  # type: ignore[attr-defined]
                    "Neo4j health check failed: provider has no driver"
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "status": "unhealthy",
                        "error": "Neo4j unavailable",
                        "timestamp": get_epoch_timestamp_in_ms(),
                    },
                )

            database = getattr(client, "database", None)

            async def _ping() -> None:
                async with driver.session(
                    database=database,
                    connection_acquisition_timeout=neo4j_acquire_timeout_sec,
                ) as session:
                    result = await session.run("RETURN 1 AS n")
                    await result.consume()

            await asyncio.wait_for(_ping(), timeout=neo4j_probe_timeout_sec)
            return JSONResponse(
                status_code=200,
                content={"status": "healthy", "timestamp": get_epoch_timestamp_in_ms()},
            )
        except TimeoutError:
            request.app.container.logger().error(  # type: ignore[attr-defined]
                "Neo4j health check timed out after %.1fs", neo4j_probe_timeout_sec
            )
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "error": "Neo4j health check timed out",
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )
        except AuthError as e:
            request.app.container.logger().error("Neo4j auth failed: %s", error_text(e))
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "error": "Neo4j auth failed",
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )
        except ServiceUnavailable as e:
            request.app.container.logger().error("Neo4j unavailable: %s", error_text(e))
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "error": "Neo4j unavailable",
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )
        except Exception:
            request.app.container.logger().error("Neo4j health check failed", exc_info=True)
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "error": "Neo4j health check failed",
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )

    # ── PostgreSQL ────────────────────────────────────────────────────────────
    if data_store == "postgres":
        try:
            # Under Node's 5s graph timeout (also the Helm probe budget): a saturated pool must answer 503, not hang the probe.
            # Not wait_for: that also waits for the cancelled ping to finish, and a stalled unit can take seconds to roll back.
            ping = spawn_detached(request.app.state.graph_provider.ping(), name="pg_graph_health_ping")
            try:
                done, _ = await asyncio.wait({ping}, timeout=PG_PROBE_TIMEOUT_SEC)
            finally:  # a timeout or the handler's own cancellation: do not leave the ping holding a pooled connection
                if not ping.done():
                    ping.cancel()
                    ping.add_done_callback(lambda t: t.cancelled() or t.exception())  # retrieved, so nothing logs "never retrieved"
            if not done:
                raise TimeoutError("PostgreSQL graph ping timed out")
            ping.result()
            return JSONResponse(status_code=200, content={"status": "healthy", "timestamp": get_epoch_timestamp_in_ms()})
        except Exception:
            request.app.container.logger().error("PostgreSQL graph health check failed", exc_info=True)
            return JSONResponse(
                status_code=503,
                content={"status": "unhealthy", "error": "PostgreSQL graph health check failed", "timestamp": get_epoch_timestamp_in_ms()},
            )

    # Unknown DATA_STORE value — treat as healthy so we don't block deployments.
    return JSONResponse(
        status_code=200,
        content={
            "status": "healthy",
            "message": f"graph-db health check not implemented for DATA_STORE={data_store}",
            "timestamp": get_epoch_timestamp_in_ms(),
        },
    )


@app.get("/health/vector-db")
async def vector_db_health_check(request: Request) -> JSONResponse:
    """Probe the configured vector database.

    Uses VECTOR_DB_TYPE to determine which provider to check (qdrant, opensearch,
    or redis). Called by the Node.js health endpoint so it doesn't need to know
    which vector DB is deployed.

    The provider is created once and cached on app.state for subsequent calls.
    """
    from app.services.vector_db.models import HealthStatus
    from app.services.vector_db.vector_db_provider_factory import (
        VectorDBProviderFactory,
    )
    from app.utils.logger import create_logger

    vector_db_type = os.getenv("VECTOR_DB_TYPE", "qdrant").lower().strip()

    try:
        # Reuse cached provider to avoid re-creating on every health check call
        provider = getattr(request.app.state, "_vector_db_health_provider", None)
        if provider is None:
            logger = create_logger("vector_db_health")
            container = request.app.container  # type: ignore[attr-defined]
            config_service = container.config_service()
            provider = await VectorDBProviderFactory.create_provider(
                logger=logger,
                config_service=config_service,
            )
            request.app.state._vector_db_health_provider = provider

        result = await provider.health_check()

        if result.status == HealthStatus.HEALTHY:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "healthy",
                    "provider": vector_db_type,
                    "version": result.server_version,
                    "latency_ms": result.latency_ms,
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )
        else:
            request.app.container.logger().warning(
                "Vector DB (%s) reported unhealthy: %s", vector_db_type, result.message
            )
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "provider": vector_db_type,
                    "error": f"{vector_db_type} health check failed",
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )
    except Exception:
        request.app.container.logger().error(
            "Vector DB (%s) health check failed", vector_db_type, exc_info=True
        )
        # Clear cached provider so next call retries connection
        request.app.state._vector_db_health_provider = None
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "provider": vector_db_type,
                "error": f"Vector DB ({vector_db_type}) health check failed",
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )


# The memory report reads every collection's configuration and Qdrant's
# telemetry (about 12s on a loaded instance) and index sizes move slowly, so it
# is reused for a few minutes. Failures are not cached.
VECTOR_DB_MEMORY_REPORT_TTL_SEC = 300.0


@app.get("/health/vector-db/memory", dependencies=[Depends(require_scopes(OAuthScopes.CONFIG_READ))])
async def vector_db_memory_check(request: Request) -> JSONResponse:
    """Whether the vector database has the memory to keep search fast.

    Advisory only: it never changes the health status. It reports the index's
    total size and Qdrant's memory (the host's RAM when no limit is set), so it
    is not in EXCLUDE_PATHS. It asks for ``config:read`` and refuses non-admins,
    as the Node.js route does, because this port can be reachable directly.
    Reuses the provider cached by ``/health/vector-db``.
    """
    from app.api.middlewares.auth import is_request_admin
    from app.services.vector_db.vector_db_provider_factory import (
        VectorDBProviderFactory,
    )
    from app.utils.logger import create_logger

    if not is_request_admin(request):
        return JSONResponse(status_code=403, content={"detail": "Admin access required"})

    state = request.app.state
    lock = getattr(state, "_vector_db_memory_lock", None)
    if lock is None:
        lock = state._vector_db_memory_lock = asyncio.Lock()
    try:
        # One report at a time: it reads every collection, and concurrent page
        # loads would each start their own. Whoever waited gets the fresh copy.
        async with lock:
            cached = getattr(state, "_vector_db_memory_report", None)
            if cached is not None and time.monotonic() - cached[0] < VECTOR_DB_MEMORY_REPORT_TTL_SEC:
                return JSONResponse(status_code=200, content=cached[1])

            provider = getattr(state, "_vector_db_health_provider", None)
            if provider is None:
                container = request.app.container  # type: ignore[attr-defined]
                provider = await VectorDBProviderFactory.create_provider(
                    logger=create_logger("vector_db_health"),
                    config_service=container.config_service(),
                )
                state._vector_db_health_provider = provider

            report = await provider.memory_report()
            content = {"status": "unsupported"} if report is None else report.to_dict()
            state._vector_db_memory_report = (time.monotonic(), content)
            return JSONResponse(status_code=200, content=content)
    except Exception:
        request.app.container.logger().warning(
            "Vector DB memory report failed", exc_info=True
        )
        return JSONResponse(
            status_code=503,
            content={"status": "unknown", "error": "Vector DB memory report failed"},
        )


# Include routes - more specific routes first
app.include_router(entity_router)
if entity_extension_router is not None:
    app.include_router(entity_extension_router)
app.include_router(toolsets_router)
app.include_router(mcp_servers_router)
app.include_router(api_toolsets_router)
app.include_router(kb_router)
install_push_routes(app)  # the push routes and the ENABLE_KB_PUSH gate (off by default)
install_ingest_routes(app)  # custom sources; they match only while ENABLE_CUSTOM_SOURCES is on
check_knowledge_hub_listing()
app.include_router(knowledge_hub_router)
app.include_router(demo_data_router)
app.include_router(connector_router)
app.add_middleware(LocalReposBodyLimit)
# The form around the file: refused before it is stored on the way in. The handler counts the file itself.
app.add_middleware(BodyLimitMiddleware, limits={CONVERT_BUFFER_PATH: CONVERT_MAX_UPLOAD_BYTES + 1024 * 1024})
app.include_router(local_repos_router)
app.include_router(coding_sessions_router)
install_secret_unavailable_handlers(app)
app.include_router(artifacts_router)
app.include_router(permission_explain_router)
app.include_router(custom_source_admin_router)
app.include_router(user_access_router)
if oauth_apps_router is not None:
    app.include_router(oauth_apps_router)
if sharing_router is not None:
    app.include_router(sharing_router)
if knowledge_hub_service_factory is not None:
    app.dependency_overrides[get_knowledge_hub_service] = knowledge_hub_service_factory


def run(host: str | None = None, port: int | None = None, workers: int | None = None, reload: bool = True) -> None:
    """Run the application.

    ``workers`` comes from the edition seam: this build always answers 1,
    because running syncs in more than one process needs exclusion this build
    does not have -- its own guard is a per-process dict plus a fail-open
    database read.

    Where the lease is active, syncs are excluded process-wide. Reindex is not
    leased — its dedup (``reindex_task_manager``) is still an in-memory dict per
    process, so a duplicate reindex landing on a different worker than the
    in-flight one can still run concurrently.
    """
    if workers is None:
        try:
            workers = max_connector_workers()
        except ValueError:
            workers = 1
    if reload and workers > 1:
        workers = 1
    from app.utils.env_utils import (
        bind_host,
        bind_port,
        uvicorn_worker_healthcheck_timeout,
    )

    host = host or bind_host()
    port = port if port is not None else bind_port(8088)
    uvicorn.run(
        "app.connectors_main:app",
        host=host,
        port=port,
        log_level="info",
        access_log=False,
        reload=reload,
        workers=workers,
        timeout_worker_healthcheck=uvicorn_worker_healthcheck_timeout(),
    )


if __name__ == "__main__":
    run(reload=False)
