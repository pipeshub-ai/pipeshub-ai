"""Single body for every connector sync task, regardless of trigger path.

Both the event path (EventService._handle_start_sync) and the startup path
(ConnectorFactory.create_and_start_sync) wrap run_sync() in this coroutine, so
the SYNCING/FULL_SYNCING start status and the IDLE end status are written in
exactly one place — inside the task itself. Writing the start status as the
task's first act (rather than before spawning) is what keeps the stored status
truthful: a task cancelled by a newer one can no longer overwrite the newer
task's status, and startup-resumed syncs become visible.
"""

import asyncio
import contextlib
import dataclasses
import functools
import inspect
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app import platform_events
from app.config.constants.arangodb import (
    AppStatus,
    CollectionNames,
    Connectors,
    PermissionModel,
)
from app.connectors.core.base.connector.connector_service import (
    ActionItem,
    ConnectorSyncSkippedError,
    IncompleteSyncError,
    action_items_json,
    connector_sync_lock,
    dispose_connector,
    note_sync_started,
    publish_connector_declaration,
)
from app.connectors.core.base.data_processor import link_catchup
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.people_merge_job import run_people_merge
from app.connectors.core.base.data_processor.permission_sync_gate import (
    LicenceNotCheckedError,
)
from app.connectors.core.base.data_store.graph_data_store import (
    ensure_written,
    is_retryable,
    is_timeout,
)
from app.connectors.core.constants import ConnectorStateKeys, SyncRunOutcome
from app.connectors.core.sync.access_kept_unread import access_kept_unread
from app.connectors.core.sync.failing_streak import (
    MAIL_AFTER_FAILED_SYNCS,
    mail_failing_streak,
    next_streak,
)
from app.connectors.core.sync.full_sync_coverage import (
    ACCESS_LIMIT_HELD,
    FullSyncCoverage,
    FullSyncSeen,
)
from app.connectors.core.sync.full_sync_delete import delete_what_full_sync_missed
from app.connectors.core.sync.resume_claim import (
    HB_CLOCK,
    HB_SEEN_AT,
    HB_SEEN_VALUE,
    coordination_now_ms,
    heartbeat_fields,
    heartbeat_is_on_an_unknown_clock,
    heartbeat_observed_dead,
    run_start_stamp,
    start_clock_fields,
)
from app.connectors.core.sync.role_checks import check_roles_after_sync
from app.connectors.core.sync.run_context import (
    GraphTimeoutBudget,
    RecordOutcome,
    SyncRunStats,
    bind_run_stats,
    bind_timeout_budget,
    close_permission_skip_scope,
    open_permission_skip_scope,
    reset_run_stats,
    reset_run_sync_id,
    reset_timeout_budget,
    set_run_sync_id,
)
from app.connectors.core.sync.shares_outside_window import (
    settle_shares_outside_window,
    settles_shares,
)
from app.connectors.core.sync.sync_coordinator import (
    REPLACED_POD_STALE_AFTER_SEC,
    SYNC_RUN_POD,
    SyncCoordinator,
    SyncLease,
    _now_ms,
    run_left_by_replaced_pod,
    this_pod,
)
from app.connectors.core.sync.sync_errors import SyncErrorCode, classify_sync_error
from app.connectors.core.sync.sync_progress import (
    SyncPhase,
    SyncProgress,
    SyncTrigger,
    current_sync_progress,
    merged_run_history,
    parse_run_history,
    reset_current_sync_progress,
    set_current_sync_progress,
)
from app.connectors.core.sync.version_time_runner import run_version_times
from app.core.org_context import for_org, spawn_detached, spawn_in_request
from app.core.org_jobs import for_each_org
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.permissions.structure_generation import note_structure_change
from app.services.rate_budget import RatePriority, budget_scope
from app.utils import error_class
from app.utils.logging_fields import bind_log_fields, log_event, reset_log_fields
from app.utils.request_context import current_request_id
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.connectors.core.base.connector.connector_service import BaseConnector
    from app.connectors.core.sync.sync_dispatcher import SyncEventDispatcher, SyncSpec

# Strong refs to detached cleanup tasks; the loop holds only weak ones.
_cleanup_tasks: set[asyncio.Task] = set()
_heartbeats: set[asyncio.Task] = set()

# The stopReason of a run whose graph write timed out, or kept colliding with other writers, past its retries.
_GRAPH_BUSY = "graph_busy"

# A running sync touches its app document's updatedAtTimestamp this often, so another process can tell a sync that is still
# making progress from one whose process died (see `sync_progress_is_stale`).
SYNC_HEARTBEAT_SECONDS = 60
# How often each connectors process looks for a SYNCING whose sync stopped making progress, when it cannot see the others'.
STALE_SYNC_REPAIR_INTERVAL_SEC = 300
_STALE_AFTER_DEFAULT_SEC = 1800
_RUNNING_STATUSES = (AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value)


def stale_sync_after_ms(logger: logging.Logger | None = None) -> int:
    """How long a SYNCING status may go without a heartbeat before another process may repair it
    (``CONNECTOR_SYNC_STALE_AFTER_SEC``, default 30 minutes, never under five heartbeats). Read per call."""
    raw = os.getenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "")
    try:
        seconds = int(raw) if raw.strip() else _STALE_AFTER_DEFAULT_SEC
    except ValueError:
        if logger is not None:
            logger.error("CONNECTOR_SYNC_STALE_AFTER_SEC=%r is not a whole number of seconds; using %d", raw, _STALE_AFTER_DEFAULT_SEC)
        seconds = _STALE_AFTER_DEFAULT_SEC
    return max(seconds, 5 * SYNC_HEARTBEAT_SECONDS) * 1000


def sync_progress_is_stale(
    doc: dict[str, Any], now_ms: int, logger: logging.Logger | None = None, *, stale_ms: int | None = None,
) -> bool:
    """A running status whose last heartbeat (updatedAtTimestamp) is older than ``stale_ms`` (default ``stale_sync_after_ms``)."""
    if doc.get("status") not in _RUNNING_STATUSES:
        return False
    window = stale_sync_after_ms(logger) if stale_ms is None else stale_ms
    updated = int(doc.get("updatedAtTimestamp") or 0)
    if doc.get(HB_CLOCK) == "pod":
        # Written from a pod clock: only a reader's note of this very value, a stale window old on the store's clock, says it stopped.
        return heartbeat_observed_dead(updated, int(doc.get(HB_SEEN_VALUE) or 0), int(doc.get(HB_SEEN_AT) or 0), now_ms, window)
    return updated < now_ms - window


def run_looks_dead(doc: dict[str, Any], now_ms: int, logger: logging.Logger | None, *, workers: int, sync_executor: bool) -> bool:
    """No heartbeat for the stale window; or, for a run a replaced pod of a one-pod release left (``run_left_by_replaced_pod``),
    for ``REPLACED_POD_STALE_AFTER_SEC``."""
    if sync_progress_is_stale(doc, now_ms, logger):
        return True
    return run_left_by_replaced_pod(doc, workers=workers, sync_executor=sync_executor) and sync_progress_is_stale(
        doc, now_ms, logger, stale_ms=REPLACED_POD_STALE_AFTER_SEC * 1000,
    )


async def observe_pod_heartbeat(graph_provider: IGraphDBProvider, connector_id: str, doc: dict[str, Any], now_ms: int) -> bool:
    """Note, on the row, the pod-clock heartbeat a reader sees now and the store's time: the start of the observation that
    ``sync_progress_is_stale`` and the boot resume use to declare it dead. Only while the row still shows that heartbeat (a run
    that moves it keeps its row; the note then goes stale and a new one is made). True when written."""
    if doc.get("status") not in _RUNNING_STATUSES or doc.get(HB_CLOCK) != "pod":
        return False
    updated = doc.get("updatedAtTimestamp")
    if doc.get(HB_SEEN_VALUE) == updated and doc.get(HB_SEEN_AT):
        return False
    return bool(await graph_provider.update_node_fields_if_match(
        connector_id, CollectionNames.APPS.value, {HB_SEEN_VALUE: updated, HB_SEEN_AT: now_ms},
        {"updatedAtTimestamp": updated, "status": doc.get("status"), HB_CLOCK: "pod"},
    ))


# On a running row: the start time (lastSyncStartedAtTimestamp) of the run a person asked to stop while it could not be stopped
# or repaired there and then (another process may run it). A later repair of that run owes no resync. Null when none.
SYNC_STOP_REQUESTED_FOR = "syncStopRequestedFor"


def stop_was_requested(doc: dict[str, Any]) -> bool:
    """A person asked to stop the very run ``doc`` shows (``SYNC_STOP_REQUESTED_FOR``)."""
    asked = doc.get(SYNC_STOP_REQUESTED_FOR)
    return asked is not None and asked == doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT)


# Reads and conditional writes of a row that keeps changing under them. Heartbeats change none of the compared fields.
_ROW_CAS_TRIES = 4


async def record_stop(graph_provider: IGraphDBProvider, connector_id: str, *, keep_request: bool = False) -> None:
    """Cancel, on the row, what was asked for before a stop: clear pendingResync and, in the same write, mark the run the row
    shows as stopped (``SYNC_STOP_REQUESTED_FOR``).

    The mark orders the stop against the writers that set the flag for a debt nobody asked for after it (a peer's boot
    catch-up, a run giving back the request of a start it could not record): each of them writes only while the row shows
    no stop of that run, so whichever comes second sees the other. A request made after the stop sets the flag as before
    and is kept. ``keep_request`` only marks: for every write after the stop was signalled, when the flag may be such a request.
    Raises when the row cannot be read or written."""
    for _ in range(_ROW_CAS_TRIES):
        doc = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        if not isinstance(doc, dict):
            return
        started = doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT)
        updates: dict[str, Any] = {}
        # Only when set: a stop with nothing to cancel writes nothing.
        if doc.get(ConnectorStateKeys.PENDING_RESYNC) and not keep_request:
            updates[ConnectorStateKeys.PENDING_RESYNC] = False
        if doc.get("status") in _RUNNING_STATUSES and started is not None and not stop_was_requested(doc):
            updates[SYNC_STOP_REQUESTED_FOR] = started
        if not updates or await graph_provider.update_node_fields_if_match(
            connector_id, CollectionNames.APPS.value, updates,
            {
                "status": doc.get("status"),
                ConnectorStateKeys.LAST_SYNC_STARTED_AT: started,
                ConnectorStateKeys.PENDING_RESYNC: doc.get(ConnectorStateKeys.PENDING_RESYNC),
            },
        ):
            return
    raise RuntimeError("the connector's row kept changing while its stop was recorded")


async def mark_if_stopped(graph_provider: IGraphDBProvider, logger: logging.Logger, connector_id: str, lease: SyncLease | None) -> None:
    """Called by the holder of ``lease`` after each write that puts its run on the row (the fence, the full-sync prep, the start): a stop
    answered before that write landed found no run to mark, so the run marks itself. Never raises: the run is halting anyway."""
    if lease is None or not lease.stop_requested.is_set():
        return
    try:
        await record_stop(graph_provider, connector_id, keep_request=True)
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="record_stop")


async def repair_stale_sync(
    graph_provider: IGraphDBProvider, connector_id: str, doc: dict[str, Any], now_ms: int, *, owe_resync: bool = True,
    requeue: bool = False,
) -> bool:
    """Mark the run ``doc`` shows as running failed and the connector IDLE, only while the stored document still shows that
    run with that heartbeat: a sync that started or touched it since keeps it. True when the repair was written.

    ``requeue``: the resume it is owed goes to the drain (QUEUED, as the capacity gate parks a start) instead of waiting for the
    next boot. The periodic repair asks for it: no boot follows it, and the drain only re-issues a QUEUED row.
    A run a person asked to stop (``stop_was_requested``) is owed nothing: the repair leaves it stopped."""
    owe_resync = owe_resync and not stop_was_requested(doc)
    queue = requeue and owe_resync
    updates: dict[str, Any] = {
        "status": AppStatus.QUEUED.value if queue else AppStatus.IDLE.value,
        "isLocked": False,
        "updatedAtTimestamp": now_ms,
        ConnectorStateKeys.LAST_SYNC_FINISHED_AT: now_ms,
        ConnectorStateKeys.LAST_SYNC_OUTCOME: SyncRunOutcome.FAILED.value,
        ConnectorStateKeys.LAST_SYNC_SUMMARY: None,
    }
    if doc.get("status") == AppStatus.FULL_SYNCING.value:
        # Its prep removed the sync points; only a full sync run to the end does the cleanup it owed.
        updates[ConnectorStateKeys.PENDING_FULL_SYNC] = True
    if owe_resync:
        # Every interrupted run is owed a resume, an incremental one too (as the start-up sweep does): a peer's resume
        # marker must not hide it from the boot. Not asked for when a person just stopped the sync (``owe_resync=False``).
        updates[ConnectorStateKeys.PENDING_RESYNC] = True
    if queue:
        updates["queuedAtTimestamp"] = now_ms
    expected = {
        "status": doc.get("status"),
        "updatedAtTimestamp": doc.get("updatedAtTimestamp"),
        ConnectorStateKeys.LAST_SYNC_STARTED_AT: doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT),
    }
    return bool(await graph_provider.update_node_fields_if_match(connector_id, CollectionNames.APPS.value, updates, expected))


async def _touch_while_running(
    graph_provider: IGraphDBProvider,
    connector_id: str,
    started_at: int,
    status: str,
    done: asyncio.Event,
    superseded: "Callable[[], None]",
    logger: logging.Logger,
) -> None:
    """Every SYNC_HEARTBEAT_SECONDS until ``done``: move updatedAtTimestamp, only while the document still shows this run
    (its start time and its running status). A refused touch means the connector is no longer this run's: another run
    started, or another process marked this one failed after it showed no progress. Then ``superseded()`` stops the run,
    and nothing more is written."""
    while True:
        try:
            await asyncio.wait_for(done.wait(), timeout=SYNC_HEARTBEAT_SECONDS)
            return
        except TimeoutError:
            pass
        try:
            touched = await graph_provider.update_node_fields_if_match(
                connector_id, CollectionNames.APPS.value, {"updatedAtTimestamp": coordination_now_ms(), **heartbeat_fields()},
                {ConnectorStateKeys.LAST_SYNC_STARTED_AT: started_at, "status": status},
            )
        except Exception as e:
            # The next beat tries again; only a run that misses beats for the whole stale window can be repaired under it.
            error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="heartbeat")
            continue
        if not touched:
            if done.is_set():
                return  # the run's own finalizer moved the status on: not another process taking over
            log_event(logger, "sync_run.superseded", level=logging.WARNING, outcome="failure")
            superseded()
            return


def _failed_run_summary(connector: "BaseConnector", error: BaseException) -> dict[str, object] | None:
    """The summary a failed run stores: the connector's own, with ``stopReason`` naming a graph store too
    busy to take the run's writes when that is why it failed. Never the error's text: a driver's message
    can quote the query's keys and values."""
    summary = getattr(connector, "last_sync_summary", None)
    if isinstance(error, SyncStartNotRecorded):
        # The run never started: its own reason stands, whatever made the start write fail.
        return summary
    processor = getattr(connector, "data_entities_processor", None)
    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, Exception) and (is_timeout(processor, cause) or is_retryable(processor, cause)):
            return {**(summary if isinstance(summary, dict) else {}), "stopReason": _GRAPH_BUSY}
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    return summary


class SyncStartNotRecorded(RuntimeError):
    """The start status and time of a run could not be written, so the run did not start (see ``run_sync_task``)."""


async def join_cleanup_tasks(timeout: float = 30.0) -> int:
    """Wait for finalizers that a second cancel detached.

    `run_sync_task` awaits its finalizer under `asyncio.shield`, so ONE cancel
    still waits — but the timeout-driven second cancel in a shutdown drain
    breaks that await and leaves `_finalize` running alone. It is then racing
    teardown: it still has to write IDLE, release the lease and publish. Closing
    Redis and the producer first is what leaves connectors SYNCING with a held
    lease after every restart.

    Returns how many were still outstanding.
    """
    pending = [t for t in _cleanup_tasks if not t.done()]
    if not pending:
        return 0
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(
            asyncio.gather(*pending, return_exceptions=True), timeout=timeout
        )
    return len(pending)


async def write_app_status(
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    connector_id: str,
    status: str,
    *,
    is_locked: bool | None = None,
    full_sync_owed: bool = False,
    full_sync_started: bool = False,
    run_started: bool = False,
    serves_request_on: dict[str, Any] | None = None,
    stop_requested: bool = False,
    raise_on_error: bool = False,
    at_ms: int | None = None,
    start_fields: dict[str, Any] | None = None,
) -> bool:
    """Status write; a failure is logged and returned as False, or raised with ``raise_on_error``.

    Returns whether the write landed, so a caller that reports the status back
    to a user can tell the difference between repaired and merely attempted.
    The start of a run is the one write a run requires (see ``run_sync_task``).

    ``full_sync_owed`` sets pendingFullSync in the same write, for a caller
    clearing a full sync that never finished (see ``_finalize``).
    ``full_sync_started`` clears it in the same write: the full sync it asked
    for is now running. A separate write to the app doc at the same moment
    fails one of the two in ArangoDB (write-write conflict, or a lock timeout).
    ``run_started`` stamps lastSyncStartedAtTimestamp, for the write that starts a run. ``at_ms`` is the time written
    (default: now). ``start_fields`` go into that start write: the link-keys stamp bound to this start
    (``link_catchup.run_start_fields``).
    ``serves_request_on``: the row, as read, whose pendingResync this start serves. The flag is cleared in the start write,
    which then lands only while the row still shows those flags and that previous start; False when it does not. So it
    clears only the request that was read, and a repeat of a write that landed is refused instead of clearing a newer one.
    ``stop_requested``: a person asked to stop this run before its start was written; the row says so from the start.
    """
    payload: dict[str, Any] = {
        "id": connector_id,
        "status": status,
        "updatedAtTimestamp": at_ms if at_ms is not None else (run_start_stamp(connector_id) if run_started else coordination_now_ms()),
    }
    if is_locked is not None:
        payload["isLocked"] = is_locked
    if full_sync_owed:
        payload[ConnectorStateKeys.PENDING_FULL_SYNC] = True
    elif full_sync_started:
        payload[ConnectorStateKeys.PENDING_FULL_SYNC] = False
    if serves_request_on is not None:
        payload[ConnectorStateKeys.PENDING_RESYNC] = False
    if run_started:
        payload[ConnectorStateKeys.LAST_SYNC_STARTED_AT] = payload["updatedAtTimestamp"]
        payload.update(start_clock_fields(connector_id, payload["updatedAtTimestamp"]))
        payload[SYNC_RUN_POD] = this_pod()
        payload.update(start_fields or {})
        if stop_requested:
            payload[SYNC_STOP_REQUESTED_FOR] = payload["updatedAtTimestamp"]
    elif status in _RUNNING_STATUSES:
        payload.update(heartbeat_fields())
    try:
        if serves_request_on is not None:
            compared = (
                ConnectorStateKeys.PENDING_RESYNC, ConnectorStateKeys.PENDING_FULL_SYNC, ConnectorStateKeys.LAST_SYNC_STARTED_AT,
            )
            return bool(await graph_provider.update_node_fields_if_match(
                connector_id, CollectionNames.APPS.value, {k: v for k, v in payload.items() if k != "id"},
                {key: serves_request_on.get(key) for key in compared},
            ))
        # The interface lets a store answer False instead of raising; that write did not land either.
        ensure_written(await graph_provider.batch_upsert_nodes([payload], CollectionNames.APPS.value), f"the {status} status")
    except Exception as e:
        if raise_on_error:
            raise
        # connector_id passed too: the repair route calls this outside a run.
        error_class.log_failure(
            logger, "sync_step.failed", e, level=logging.ERROR,
            step="status_write", app_status=status, connector_id=connector_id,
        )
        return False
    return True


async def _run_sync_alone(connector: "BaseConnector", connector_id: str) -> None:
    """run_sync, after any user-link pass on this connector has finished (see link_new_users)."""
    async with connector_sync_lock(connector_id):
        note_sync_started(connector_id)
        await connector.run_sync()


async def _run_until_aborted(connector: "BaseConnector", lease: SyncLease) -> None:
    """Run the sync, cutting it short if the lease is lost or a stop arrives.

    Cancellation lands at the next await point, which for an await-dense
    run_sync() is milliseconds — but a connector sitting in a long blocking
    call in a worker thread will take as long as that call takes, exactly as
    task.cancel() does today.
    """
    sync = asyncio.ensure_future(_run_sync_alone(connector, lease.connector_id))
    abort = asyncio.ensure_future(lease.wait_aborted())
    try:
        await asyncio.wait({sync, abort}, return_when=asyncio.FIRST_COMPLETED)
        if sync.done():
            await sync  # re-raise whatever the sync itself raised
            return
    finally:
        abort.cancel()
        # Also reached when this task is cancelled from outside (/sync/stop,
        # shutdown). asyncio.wait leaves the futures it waited on running, so
        # without this the sync outlives the lease release and the cleanup.
        if not sync.done():
            sync.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sync


def resumes_interrupted_full_sync(app: dict | None) -> bool:
    """Whether a MANUAL connector is owed the full sync a restart cut short.

    MANUAL means "not on a schedule", not "abandon a sync someone started". A
    full sync cut short by a restart or a crash leaves both pendingFullSync and
    pendingResync (``_finalize``, ``connectors_main.reset_stale_sync_state``).
    pendingFullSync alone is not enough: saving new filters sets it, and so
    does stopping a full sync, and neither of those should start a MANUAL
    connector by itself. The stop route clears pendingResync, so a stop holds.

    And only a connector that can run at all, the same states the start path
    refuses (``event_service._start_sync_with_lease``): not disabled, not
    signed out, not being deleted. A QUEUED one is left to the startup drain,
    which re-issues it after this; publishing it here too would run it twice.

    Asked twice: at boot, before publishing the resume, and by the start handler
    for the event that resume published (``bootResume``), since a stop can land
    in between and the start path does not otherwise read pendingResync.
    """
    if not app:
        return False
    return (
        bool(app.get(ConnectorStateKeys.PENDING_FULL_SYNC))
        and bool(app.get(ConnectorStateKeys.PENDING_RESYNC))
        and app.get(ConnectorStateKeys.IS_ACTIVE) is not False
        and app.get(ConnectorStateKeys.IS_AUTHENTICATED) is not False
        and app.get("status") not in (AppStatus.QUEUED.value, "DELETING")
    )


# Waits between attempts at the end-of-run status write. A graph restart takes
# tens of seconds; a run that gives up leaves the connector showing a sync that
# no longer runs, and the next one refused, until the service restarts.
_IDLE_WRITE_RETRY_DELAYS_S: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 20.0, 30.0)
# The lease is released after the failing-sync count and notice, so a slow graph or broker must not hold it.
_NOTICE_TIMEOUT_S = 10.0


async def _deleting_or_gone(graph_provider: IGraphDBProvider, connector_id: str) -> bool:
    """Raises when the app cannot be read: a graph that cannot be reached must not read as a delete."""
    doc = await graph_provider.get_document(
        document_key=connector_id, collection=CollectionNames.APPS.value, raise_on_error=True
    )
    return not doc or doc.get("status") == "DELETING"


async def _store_idle(
    graph_provider: IGraphDBProvider, connector_id: str, fields: dict[str, Any], unserved_start: int | None,
) -> bool:
    """One IDLE write. With ``unserved_start`` (see ``_finalize``), the request that start cleared goes back in the same write,
    only while the row shows that start and no stop of it."""
    if unserved_start is not None:
        for _ in range(_ROW_CAS_TRIES):
            doc = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
            if not isinstance(doc, dict) or doc.get("status") == "DELETING":
                return False
            if (
                doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT) != unserved_start  # the clear never landed
                or stop_was_requested(doc)
            ):
                break
            if await graph_provider.update_node_fields_if_match(
                connector_id, CollectionNames.APPS.value, {**fields, ConnectorStateKeys.PENDING_RESYNC: True},
                {
                    "status": doc.get("status"),
                    ConnectorStateKeys.LAST_SYNC_STARTED_AT: unserved_start,
                    SYNC_STOP_REQUESTED_FOR: doc.get(SYNC_STOP_REQUESTED_FOR),
                },
            ):
                return True
        else:
            raise RuntimeError("the connector's row kept changing while its run was ended")
    # An update, not the upsert write_app_status does: it cannot create
    # the node if a delete landed since the read.
    # False when no node matched (the App went since the read): nothing was stored.
    return await graph_provider.update_node(connector_id, CollectionNames.APPS.value, fields) is not False


async def _write_idle(
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    connector_id: str,
    lease: SyncLease | None,
    org_id: str | None,
    fields: dict[str, Any],
    unserved_start: int | None = None,
) -> bool:
    """The run's IDLE write, retried while the graph cannot be reached; True once it is stored."""
    from app.services.cache.invalidation_hooks import notify_principals_changed

    delays = iter(_IDLE_WRITE_RETRY_DELAYS_S)
    while True:
        try:
            # Not over a delete: the status is an upsert, so writing it after the
            # delete removed the doc resurrected a ghost App node, and writing it
            # during one let a second DELETE through the "already deleting" guard.
            if await _deleting_or_gone(graph_provider, connector_id):
                logger.info("Not writing IDLE: the connector is being deleted")
                return False
            # A served search reads this connector with the stamps once it is IDLE, so what the sync wrote is in the cached viewer scopes first:
            # the version moves before the status does (the call after dispose stays, for the record caches).
            await notify_principals_changed(org_id)
            return await _store_idle(graph_provider, connector_id, fields, unserved_start)
        except Exception as e:
            delay = next(delays, None)
            error_class.log_failure(
                logger, "sync_step.failed", e, level=logging.ERROR, step="idle_write",
                retry_in_s=delay,
            )
            if delay is None:
                return False
        await asyncio.sleep(delay)
        # Someone else owns the connector now; its status is not ours to write.
        if lease is not None and lease.lost.is_set():
            return False


async def _finalize(
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    connector_id: str,
    lease: SyncLease | None,
    coordinator: SyncCoordinator | None,
    connector: "BaseConnector | None" = None,
    resync_spec: object | None = None,
    org_id: str | None = None,
    *,
    full_sync_cut_short: bool = False,
    full_sync_still_requested: bool = False,
    scope_generation: int | None = None,
    stamp_scopes: bool = False,
    outcome: SyncRunOutcome | None = None,
    summary: dict[str, object] | None = None,
    action_items: "list[ActionItem] | None" = None,
    permission_warnings: list[dict[str, Any]] | None = None,
    run_record: dict[str, object] | None = None,
    access_gate: DataSourceEntitiesProcessor | None = None,
    notice_connector: "BaseConnector | None" = None,
    superseded: bool = False,
    streak: int | None = None,
    run_started_at: int | None = None,
    unserved_start: int | None = None,
) -> None:
    """Write IDLE, then release — in that order, in one detached task.

    Order is load-bearing: releasing first would let the next owner write
    SYNCING and have our IDLE land on top of it.

    Both steps live in the same task because `await asyncio.shield(...)` raises
    on a second cancel while the shielded task keeps running. Anything placed
    after that await — the release in particular — would simply never run, and
    the lease would then pin the connector for a full TTL.

    A lost lease means someone else owns the connector now, so we must not write
    its status; the CAS release is still safe (it no-ops) and keeps bookkeeping
    tidy.

    ``full_sync_cut_short``: a full sync that stopped before it finished — a
    restart, a stop, a crash in ``run_sync`` — or whose removal of what it did
    not see failed or was skipped because its prep could not reset the sync
    points. The links of whatever it did not see are only removed once a full
    sync runs to the end. The flag that asks for one goes in the same write as
    IDLE: the connector is never seen IDLE without it.

    ``full_sync_still_requested``: the run (full or incremental) was cut short by this service
    shutting down, not by a person stopping it or by the sync failing. The
    request it was serving is still owed, so pendingResync goes in the same
    write, and the next boot resumes it (a full sync even on a MANUAL connector,
    see ``resumes_interrupted_full_sync``). Not written when
    the lease was lost: the new owner runs the connector, not the next boot.

    ``outcome`` goes in the same write too, with the finish time, so "last synced"
    means the last run that ended rather than the last write to the app doc.

    ``run_record`` is the run's progress folded into history (``syncRuns``,
    ``lastSyncError``, and ``syncProgress`` cleared), also in that write: the
    connector is never seen IDLE with a live progress snapshot still on it.
    ``access_gate``: the run's processor. First of all, a limit the run owes and could not set at its first skipped
    permission write (``limit_after_skipped_writes``) is set here: in this task, so no cancel of the run skips it, and
    before IDLE and the release, so the next run starts on a limited connector.

    ``superseded``: the run's heartbeat found the connector no longer its own (another run started, or another
    process marked it failed). As with a lost lease, its status is not written.

    ``streak``: the failed-syncs count the run's end line was levelled by; None reads it here.

    ``run_started_at``: the start this run stamped, to tell its row from another run's.
    ``unserved_start``: that start, when no write of it was answered and one of them cleared the pendingResync the run was to
    serve. If it did land, the request goes back in the IDLE write, which is retried; if it did not, the flag was never cleared.
    """
    if access_gate is not None:
        try:
            await access_gate.limit_after_skipped_writes(connector_id)
        except Exception as e:
            error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="limit_after_skips")
    owed = {ConnectorStateKeys.PENDING_FULL_SYNC: True} if full_sync_cut_short else {}
    # Any run the shutdown cut short, incremental ones too: the boot resume of a connector is skipped for a window once a
    # peer has resumed it, unless the connector is flagged as interrupted after that (see ``resume_claim``).
    still_requested = {ConnectorStateKeys.PENDING_RESYNC: True} if full_sync_still_requested else {}
    finished_at = coordination_now_ms()  # the store's clock: an interruption is ordered against a resume marker by it
    ended = (
        {
            ConnectorStateKeys.LAST_SYNC_FINISHED_AT: finished_at,
            ConnectorStateKeys.LAST_SYNC_OUTCOME: outcome.value,
            # Text, so every graph store can hold it; None clears an older run's summary.
            ConnectorStateKeys.LAST_SYNC_SUMMARY: json.dumps(summary, default=str) if summary else None,
            **(run_record or {}),
        }
        if outcome is not None else {}
    )
    if isinstance(action_items, list):
        ended[ConnectorStateKeys.ACTION_ITEMS] = action_items_json(action_items)
    if isinstance(permission_warnings, list):
        # Text, as Neo4j holds no list of objects.
        ended[ConnectorStateKeys.PERMISSION_WARNINGS] = json.dumps(permission_warnings) if permission_warnings else None
    # Read first: ownership is judged after this await, right before the write.
    if streak is None:
        streak = await _failed_syncs_in_a_row(graph_provider, logger, connector_id, outcome)
    owns_status = not superseded and (lease is None or not lease.lost.is_set())
    if streak is not None:
        ended[ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW] = streak
    if owns_status:
        written = await _write_idle(
            graph_provider, logger, connector_id, lease, org_id,
            {"status": AppStatus.IDLE.value,
             "updatedAtTimestamp": finished_at,
             **owed, **still_requested, **ended},
            unserved_start,
        )
        # The run's connector even when another owns its disposal; `connector` is only for that.
        sender = notice_connector or connector
        if written and streak and streak >= MAIL_AFTER_FAILED_SYNCS and sender is not None:
            async def notice() -> None:
                if not await _deleting_or_gone(graph_provider, connector_id):
                    await mail_failing_streak(sender, streak, logger)

            with contextlib.suppress(Exception):  # an app that cannot be read gets no mail; the run has ended
                await asyncio.wait_for(notice(), _NOTICE_TIMEOUT_S)
    elif owed:
        # The new owner's status is not ours to write, but the debt is: whatever
        # it runs next must be a full sync. Only ever set, so it cannot undo
        # anything the new owner wrote, and update_node cannot create the node.
        try:
            await graph_provider.update_node(connector_id, CollectionNames.APPS.value, owed)
        except Exception as e:
            error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="owed_full_sync")
    if lease is not None and coordinator is not None:
        await coordinator.end(lease)
    if connector is not None:
        # Built for this run only, so its HTTP sessions and producer die with it.
        try:
            await dispose_connector(connector)
        except Exception as e:
            error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="dispose")

    # The sync may have added or removed records; drop the query service's
    # cached view of this connector so the next search sees them. Every entry
    # path (event, factory startup resume) ends here, so this is the one place
    # it has to be done.
    from app.services.cache.invalidation_hooks import notify_connector_sync_completed

    try:
        await notify_connector_sync_completed(connector_id, org_id)
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="cache_invalidation")

    # A slot just freed, so anything parked at the limit can go. Failures here
    # must not escape: this runs in a detached finalizer whose real job is the
    # status write and the lease release above.
    try:
        await drain_queued_syncs(graph_provider, logger)
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="drain")

    # Re-issue any resync that was declined while this one held the lease.
    # After the release, so it can take the lease; after the drain, so it
    # queues behind connectors that were already waiting instead of taking the
    # slot it just gave up -- a connector whose schedule is shorter than its
    # sync would otherwise hold a slot for ever. Not during shutdown: the next
    # boot resumes every connector anyway.
    if resync_spec is not None and getattr(coordinator, "shutting_down", False) is not True:
        await _reissue_pending_resync(graph_provider, logger, connector_id, resync_spec, run_started_at)

    # Last: a stamp of a large connector takes minutes, and nothing above may wait for it.
    await _kh_scope_end(graph_provider, logger, connector_id, scope_generation, stamp=stamp_scopes)


async def _kh_scope_begin(
    graph_provider: IGraphDBProvider, logger: logging.Logger, connector_id: str
) -> int | None:
    """Mark the connector's knowledge hub scopes stale before a sync writes; the generation this run owns."""
    try:
        return await graph_provider.kh_scope_mark_stale(connector_id)
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="kh_scope_begin")
        return None


async def _kh_scope_end(
    graph_provider: IGraphDBProvider, logger: logging.Logger, connector_id: str,
    generation: int | None, *, stamp: bool,
) -> None:
    """End this run's mark and, when the scope listing is enabled, re-stamp from what it left."""
    if generation is None:
        return
    try:
        await graph_provider.kh_scope_sync_ended(connector_id, generation)
        if stamp and await graph_provider.kh_scope_enabled():
            await graph_provider.kh_scope_stamp(connector_id)
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="kh_scope_end")


# How long a queued connector may sit with its request already submitted before
# the drain assumes the event was lost and re-issues it.
_QUEUE_GRACE_MS = 120_000

#: Sanity bound on one drain pass. Not a concurrency limit — `begin()` is that.
_DRAIN_MAX_PER_PASS = 500


async def drain_queued_syncs(
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
) -> list[str]:
    """Start syncs parked at the concurrency limit, now that a slot has freed.

    Edge-triggered off the end of a sync, which is exactly when capacity
    changes. The status write is what the UI reads; pendingResync is what makes
    the request survive a restart, so both are cleared only once the re-issue
    is actually accepted.
    """
    from app.connectors.core.sync.sync_coordinator import get_coordinator
    from app.connectors.core.sync.sync_dispatcher import get_dispatcher

    dispatcher = get_dispatcher()
    coordinator = get_coordinator()
    if dispatcher is None or coordinator is None:
        return []

    # Deliberately NOT bounded by this worker's free slots. Publishing is not
    # admission: submit() puts an event on the topic, and `begin()` at consume
    # time is what grants a slot — on whichever worker picks it up. Budgeting by
    # the draining worker's own running_count() was wrong twice over: that worker
    # can be full while the rest of the fleet is idle, and it does not run the
    # syncs it releases. Measured at n=70 it released ~7 connectors per 87-second
    # burst instead of keeping the pipeline full — 456s against 115s, a 4x loss.
    #
    # Over-publishing is cheap and self-correcting: the consumer's capacity gate
    # meters arrivals, and anything admitted past the limit is answered
    # AT_CAPACITY and stays QUEUED. The cap is a sanity bound on a pathological
    # queue, not a throttle.

    # Every worker's finalizer fires this, and they would all publish for the
    # same rows: one submission is accepted and the losers re-flag what the
    # winner just cleared. One worker per pass is enough — the next completion
    # takes the next turn.
    if not await coordinator.try_claim_once("drain", 5_000):
        return []

    # try_claim_once only separates processes. Finalizers in one process run
    # concurrently too (a shutdown fires them all at once), and two passes over
    # the same rows each published every queued connector.
    async with _drain_lock():
        # One pass serves every org, and its runtime callers sit inside one org's context, where binding another raises OrgMismatch.
        return await spawn_detached(_drain_once(graph_provider, logger, dispatcher), name="drain_queued_syncs")


_DRAIN_LOCKS: dict[str, asyncio.Lock] = {}


def _drain_lock() -> asyncio.Lock:
    return _DRAIN_LOCKS.setdefault("drain", asyncio.Lock())


async def _drain_once(
    graph_provider: IGraphDBProvider, logger: logging.Logger, dispatcher: "SyncEventDispatcher"
) -> list[str]:
    """Gather every active org's queue, each under its org, then publish oldest first across orgs within one budget."""
    from app.connectors.core.sync.sync_coordinator import get_coordinator
    from app.connectors.core.sync.sync_dispatcher import SubmitResult

    owed: list[tuple[str, dict, dict]] = []     # (org id, queued doc, app doc)
    owners: dict[str, bool] = {}                # owed connector id -> claimed by an org visited so far
    failed: list[str] = []                      # orgs whose read or app listing failed this pass
    try:
        await for_each_org(
            graph_provider, "drain_queued_syncs",
            functools.partial(_read_org_queue, graph_provider, logger, owed, owners, failed), logger, active=True,
        )
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="drain")
        return []
    lost = sorted(cid for cid, mine in owners.items() if not mine)
    if not owed and not lost:
        return []

    # A coordinator that can count free slots exactly (one process) gets only as
    # many releases as it can admit. Publishing the whole queue on every
    # completion made each of those events bounce back to QUEUED -- a read and a
    # write per queued connector per completion. One that cannot (a fleet, where
    # another worker may have room) keeps publishing everything.
    budget_fn = getattr(get_coordinator(), "drain_budget", None)
    budget = budget_fn() if callable(budget_fn) else None
    budget = budget if isinstance(budget, int) else None
    if budget is not None and budget <= 0:
        return []
    # A failed org may own them (Arango and Neo4j show its queue to the next org): no ownership claim without every org's answer.
    if lost and not failed:
        logger.warning(
            "Pending resync flagged on connectors that belong to no active org; leaving them alone",
            extra={"unowned": len(lost), "target_connector_ids": ",".join(lost)},
        )

    # Oldest first, by when each connector entered the queue, across orgs.
    # Unordered, whoever the org traversal met first won every freed slot.
    def arrived(entry: tuple[str, dict, dict]) -> int:
        doc = entry[1]
        return int(doc.get("queuedAtTimestamp") or doc.get("updatedAtTimestamp") or 0)

    started: list[str] = []
    for org_id, doc, app in sorted(owed, key=arrived):
        if budget is not None and len(started) >= budget:
            break
        if len(started) >= _DRAIN_MAX_PER_PASS:
            logger.warning(
                "Drain hit its per-pass cap; the next completion or sweep takes the rest",
                extra={"cap": _DRAIN_MAX_PER_PASS, "still_queued": len(owed) - len(started)},
            )
            break
        # Published under its own org, so the event is signed for the org it names.
        with for_org(org_id, job="drain_queued_syncs"):
            if await dispatcher.submit(_resync_spec(org_id, app)) is not SubmitResult.ACCEPTED:
                continue
            started.append(doc["id"])
            # Restamp as well as clear: the staleness arm re-issues anything
            # older than the grace window, and without a fresh timestamp a row whose
            # event never arrives qualifies again on every later pass, forever.
            # Only while it is still queued: once the event has started a run, the flag is that run's.
            try:
                await graph_provider.update_node_fields_if_match(
                    doc["id"],
                    CollectionNames.APPS.value,
                    {
                        ConnectorStateKeys.PENDING_RESYNC: False,
                        "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
                    },
                    {"status": AppStatus.QUEUED.value},
                )
            except Exception as e:
                # Published already; the flag stays set, so a later pass re-issues it. One connector's write must not stop the pass.
                error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="drain", target_connector_id=doc["id"])

    if started:
        logger.info(
            "Released queued syncs", extra={"released": len(started), "target_connector_ids": ",".join(started)}
        )
    return started


def _is_inactive(doc: dict) -> bool:
    # A connector disabled or signed out while it waited is owed nothing: the
    # start path would skip it, so publishing it only repeats on every pass.
    return doc.get(ConnectorStateKeys.IS_ACTIVE) is False or doc.get(ConnectorStateKeys.IS_AUTHENTICATED) is False


def _is_owed(doc: dict, stale_before: int) -> bool:
    # pendingResync marks not-yet-submitted, so the next drain does not re-issue
    # a connector whose event is already in flight. Status stays QUEUED until the
    # sync starts and writes SYNCING, so anything watching still sees work owed.
    #
    # A submitted request whose event never arrives would otherwise strand the
    # connector: QUEUED, unflagged, and invisible to every later drain. After the
    # grace window it is treated as owed again. A duplicate of an event that did
    # arrive late is harmless: the start path drops a request older than the sync
    # already running for it.
    return bool(doc.get(ConnectorStateKeys.PENDING_RESYNC)) or int(doc.get("updatedAtTimestamp") or 0) < stale_before


async def _read_org_queue(
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    owed: list[tuple[str, dict, dict]],
    owners: dict[str, bool],
    failed: list[str],
    org_id: str,
) -> None:
    """One org's part of a drain pass, run under that org: drop its inactive queued connectors, note its owed ones.

    App documents do not carry their org, so a queued connector is this org's only if the org's ``orgAppRelation`` edges list it.
    """
    try:
        queued = await graph_provider.get_nodes_by_field_in(
            CollectionNames.APPS.value,
            "status",
            [AppStatus.QUEUED.value],
            [
                "id", ConnectorStateKeys.PENDING_RESYNC, "updatedAtTimestamp", "queuedAtTimestamp",
                ConnectorStateKeys.IS_ACTIVE, ConnectorStateKeys.IS_AUTHENTICATED,
            ],
        )
        stale_before = _now_ms() - _QUEUE_GRACE_MS
        # Arango and Neo4j answer every org's queue whatever is bound: skip what an earlier org has claimed (first org wins), and list
        # this org's apps only when something is left to act on.
        actionable = [
            doc for doc in queued or []
            if doc.get("id") and not owners.get(doc["id"]) and (_is_inactive(doc) or _is_owed(doc, stale_before))
        ]
        apps = {
            app.get("_key") or app.get("id"): app
            for app in await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True) or []
        } if actionable else {}
    except Exception as e:
        # Under for_org: the line carries this org's org_id.
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="drain")
        failed.append(org_id)
        return

    for doc in actionable:
        cid = doc["id"]
        app = apps.get(cid)
        if app is None:                             # another org's, or linked to none
            if _is_owed(doc, stale_before):
                owners.setdefault(cid, False)
        elif _is_inactive(doc):
            owners[cid] = True
            try:
                await graph_provider.update_node(
                    cid,
                    CollectionNames.APPS.value,
                    {
                        "status": AppStatus.IDLE.value,
                        ConnectorStateKeys.PENDING_RESYNC: False,
                        "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
                    },
                )
                logger.info("Dropped the queued sync of an inactive connector", extra={"target_connector_id": cid})
            except Exception as e:
                error_class.log_failure(
                    logger, "sync_step.failed", e, level=logging.ERROR, step="drain", target_connector_id=cid
                )
        elif app.get(ConnectorStateKeys.IS_ACTIVE) is not True:
            # The start path skips an App with isActive unset, and get_org_apps(active_only=True) never resolved one.
            owners.setdefault(cid, False)
        else:
            owners[cid] = True
            owed.append((org_id, doc, app))


def _resync_spec(org_id: str, app: dict) -> "SyncSpec":
    from app.connectors.core.sync.sync_dispatcher import SyncSpec

    # full_sync stays False: the start path already merges the
    # connector's own pendingFullSync flag, and deciding it here too
    # would put that decision in two places.
    return SyncSpec(
        connector_id=app.get("_key") or app.get("id"),
        connector_name=(app.get("type") or app.get("name") or "").replace(" ", "").lower(),
        org_id=org_id,
    )


async def _reissue_pending_resync(
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    connector_id: str,
    resync_spec: object,
    run_started_at: int | None = None,
) -> None:
    """Hand back a request that arrived while this connector was busy.

    A fast path, not the guarantee. It only fires if this process survives to
    its finalizer, and it reads the flag at a moment the declining request may
    not have written it yet. A later pass over connectors still flagged
    `pendingResync` is what makes the request durable; anything missed here is
    picked up there.

    So the flag is cleared only once the resync is actually accepted. Clearing
    it first — as this did — turned every failed publish into a silently lost
    request, with nothing left in the document for the sweep to find.
    And only while the row still shows the run it was read on: a run that started
    since serves the request or owes its own.

    The lease is already released, so another process may be running the connector
    where its consumer cannot see it. A live run on the row that is not
    ``run_started_at`` keeps the flag, and its finish hands it back; the event
    carries a row fence, so a run that starts before it is consumed is not
    started beside either.
    """
    from app.connectors.core.sync.sync_dispatcher import SubmitResult, get_dispatcher

    try:
        doc = await graph_provider.get_document(
            document_key=connector_id, collection=CollectionNames.APPS.value
        )
        if not doc or not doc.get(ConnectorStateKeys.PENDING_RESYNC):
            return
        started = doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT)
        running = doc.get("status") in _RUNNING_STATUSES
        if running and started != run_started_at and (
            heartbeat_is_on_an_unknown_clock(doc) or not sync_progress_is_stale(doc, coordination_now_ms(), logger)
        ):
            logger.info("Pending resync left to the run that is alive now")
            return
        dispatcher = get_dispatcher()
        if dispatcher is None:
            logger.warning("Pending resync not re-issued here (no dispatcher); left flagged for the sweep")
            return
        result = await dispatcher.submit(dataclasses.replace(
            resync_spec,
            trigger="follow_up",
            row_fence=uuid4().hex,
            # A running row here is over: this run's own (its IDLE write failed), or a dead one.
            resume_over_run=(int(started or 0), int(doc.get("updatedAtTimestamp") or 0)) if running else None,
        ))
        if result is not SubmitResult.ACCEPTED:
            # Still pending by definition — leave the flag for the sweep.
            logger.warning("Re-issued resync was not accepted; left flagged", extra={"submit_result": result.value})
            return
        await graph_provider.update_node_fields_if_match(
            connector_id,
            CollectionNames.APPS.value,
            {ConnectorStateKeys.PENDING_RESYNC: False},
            {
                "status": doc.get("status"), ConnectorStateKeys.LAST_SYNC_STARTED_AT: started,
                # A run judged dead that beat again: the consumer left the request on it, and this flag is that request.
                "updatedAtTimestamp": doc.get("updatedAtTimestamp"),
            },
        )
        logger.info("Re-issued the declined resync")
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="reissue")


def _begin_full_sync_run(
    connector: "BaseConnector", connector_id: str
) -> tuple[Any, FullSyncSeen | None]:
    """Have the connector's processor note what this full sync writes."""
    processor = getattr(connector, "data_entities_processor", None)
    begin = getattr(processor, "begin_full_sync_run", None)
    run = begin(connector_id) if callable(begin) else None
    return (processor, run) if isinstance(run, FullSyncSeen) else (None, None)


# Connectors whose next full sync is the retry owed by one that skipped part of the source.
# shortcut: in memory, so a restart or another sync process may owe one more retry; persist it if that matters.
_INCOMPLETE_FULL_SYNC_RETRYING: set[str] = set()


async def _finish_full_sync_memberships(
    connector: "BaseConnector",
    connector_id: str,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    seen: FullSyncSeen,
) -> bool:
    """Give groups whose members came one at a time the full list, in one write
    each; only now is that list known to be complete. False when that failed
    and another full sync is owed."""
    finish = getattr(getattr(connector, "data_entities_processor", None), "finish_full_sync_memberships", None)
    if not callable(finish):
        return True
    try:
        await finish(connector_id, seen)
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="finish_memberships")
        await note_structure_change(graph_provider, connector_id, logger)  # part of it may have run
        return False
    return True


def _full_sync_coverage(connector: "BaseConnector", seen: FullSyncSeen | None = None) -> FullSyncCoverage:
    coverage = getattr(connector, "full_sync_coverage", None)
    coverage = coverage() if callable(coverage) else None
    coverage = coverage if isinstance(coverage, FullSyncCoverage) else FullSyncCoverage()
    if seen is not None and seen.has_gap and coverage.complete:
        # Stored nodes the sync meant to keep went unnoted: the unlink would take their links.
        return dataclasses.replace(coverage, complete=False)
    return coverage


def _reads_whole_source(coverage: FullSyncCoverage) -> bool:
    """Whether a full sync with this coverage can account for the access of every record the connector keeps: the
    source lists everything it holds. A date window is fine: a record outside it loses its grants in the unlink, and
    its shares the source does not confirm before the limit lifts (``settle_shares_outside_window``)."""
    return coverage.lists_everything


async def _records_in_counts(connector: "BaseConnector", connector_id: str, graph_provider: IGraphDBProvider) -> int | None:
    """How many records the connector's own counts show now; None when that cannot be read."""
    org_id = getattr(getattr(connector, "data_entities_processor", None), "org_id", None)
    try:
        result = await graph_provider.get_connector_stats(org_id, connector_id, include_entities=False)
        return int(result["data"]["stats"]["total"]) if result.get("success") else None
    except Exception:
        return None


async def _unlink_what_full_sync_missed(
    connector: "BaseConnector",
    connector_id: str,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    seen: FullSyncSeen,
) -> bool:
    """After a full sync ran to the end, unlink the nodes it did not see.

    This is the removal the full sync used to do before it started: stale links
    and revoked access go, but only once the sync has seen everything it is
    going to see. Returns False when another full sync is owed: the removal
    failed, or the sync skipped part of the source (one retry, not a chain of them).
    """
    coverage = _full_sync_coverage(connector, seen)
    if not coverage.lists_everything:
        logger.debug("Full sync: the source lists only part of itself; nothing is unlinked")
        if not coverage.complete:
            return True
        # The groups' members were still read in full, so a member removed at the source goes.
        return await _finish_full_sync_memberships(connector, connector_id, graph_provider, logger, seen)
    if not coverage.complete:
        logger.warning(
            "Full sync skipped part of the source after an error; nothing it did not see is unlinked this time"
        )
        # Owe one retry, not one per retry: a source that always fails part of the
        # way (a quota, one unreadable item) would otherwise run in full forever.
        if connector_id in _INCOMPLETE_FULL_SYNC_RETRYING:
            _INCOMPLETE_FULL_SYNC_RETRYING.discard(connector_id)
            return True
        _INCOMPLETE_FULL_SYNC_RETRYING.add(connector_id)
        return False
    _INCOMPLETE_FULL_SYNC_RETRYING.discard(connector_id)
    if seen.count() == 0:
        # A sync that wrote nothing at all most likely failed without saying so.
        logger.warning("Full sync wrote nothing; leaving every link in place")
        return True
    if not await _finish_full_sync_memberships(connector, connector_id, graph_provider, logger, seen):
        return False
    # The unlink below recomputes, so it only touches what this left: kept, outside the window, valve, dry-run.
    if not await delete_what_full_sync_missed(connector, connector_id, graph_provider, logger, seen, coverage):
        await note_structure_change(graph_provider, connector_id, logger)
        return False
    try:
        processor = getattr(connector, "data_entities_processor", None)
        if isinstance(processor, DataSourceEntitiesProcessor):
            # Groups and roles it skipped writing while unlicensed keep their members and grants.
            await processor.keep_skipped_groups(connector_id)
        # An unlinked record leaves the connector's counts though it is still stored, and unlinking a group takes its
        # records along: only the counts themselves say how many left. A record unlinked by an earlier sync is not in them.
        progress = current_sync_progress(connector_id)
        before = None if progress is None else await _records_in_counts(connector, connector_id, graph_provider)
        deleted, ok = await graph_provider.unlink_nodes_missed_by_full_sync(
            connector_id,
            seen.by_collection,
            window_start_ms=coverage.window_start_ms,
            windowed_group_types=coverage.windowed_group_types,
        )
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="unlink")
        await note_structure_change(graph_provider, connector_id, logger)  # part of it may have run
        return False
    if deleted or not ok:
        # a structural write made outside the transaction store (it removes hierarchy, group, inherit and grant edges)
        await note_structure_change(graph_provider, connector_id, logger)
    if ok:
        logger.info("Full sync removed the edges of nodes it did not see", extra={"removed_edges": deleted})
        if deleted and progress is not None and before is not None:
            after = await _records_in_counts(connector, connector_id, graph_provider)
            if after is not None:
                progress.note_removed(before - after)
        await _note_full_sync_unlinked(connector, logger)
    return bool(ok)


# How often a running sync's snapshot is written to its app doc. The UI polls at
# about this pace while a sync runs; writes are skipped when nothing changed.
_PROGRESS_WRITE_INTERVAL_S = 5.0
_PROGRESS_WRITER_STOP_TIMEOUT_S = 5.0
# Bounded: the IDLE write waits on it.
_HISTORY_REREAD_TIMEOUT_S = 10.0


# get_document answers None for a failed read as well as a missing doc.
HISTORY_UNREAD = object()


async def _write_progress_while_running(
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    connector_id: str,
    progress: SyncProgress,
    lease: SyncLease | None,
    run_mark: dict[str, Any],
    done: asyncio.Event,
) -> None:
    """Keep ``syncProgress`` on the app doc current until ``done``: a write already sent then is let finish, no other is begun.

    An update, never an upsert, so it cannot resurrect a connector deleted
    mid-run, and only while the doc still carries ``run_mark`` (this run's status
    and start time): a write that outlives the wait at the run's end is dropped,
    on an IDLE doc and on the next run's alike.
    Failures are logged and retried on the next tick: progress is for people to
    look at, and must never fail the sync.
    """
    written = -1
    while not done.is_set():
        if lease is not None and lease.lost.is_set():
            # Someone else owns the connector now; its doc is theirs to write.
            return
        version = progress.version
        if version != written:
            try:
                if await graph_provider.update_node_fields_if_match(
                    connector_id,
                    CollectionNames.APPS.value,
                    {ConnectorStateKeys.SYNC_PROGRESS: json.dumps(progress.snapshot(), default=str)},
                    run_mark,
                ):
                    written = version
            except Exception as e:
                logger.debug(f"Could not write sync progress for {connector_id}: {e}")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(done.wait(), timeout=_PROGRESS_WRITE_INTERVAL_S)


def _left_unread(connector: "BaseConnector") -> dict[str, object] | None:
    """What a partial run says it left out (``last_sync_summary["skipped"]``, when that is a text), as the connector's
    card shows it."""
    summary = getattr(connector, "last_sync_summary", None)
    skipped = summary.get("skipped") if isinstance(summary, dict) else None
    return classify_sync_error(IncompleteSyncError(skipped)) if skipped and isinstance(skipped, str) else None


def _run_record(
    progress: SyncProgress,
    outcome: SyncRunOutcome,
    stored_runs: object,
    *,
    error: dict[str, object] | None,
    skip_code: str | None,
    started_by: str | None,
    unread: dict[str, object] | None = None,
) -> dict[str, object]:
    """The app-doc fields that close a run: history, the failure reason, and no live snapshot.

    When the history could not be read, it is left alone, and so is the last
    failure: writing this run alone would replace the stored runs, and the card
    reads the latest run from the history, so the two must move together.
    """
    entry = progress.run_entry(
        outcome=outcome.value,
        finished_at=get_epoch_timestamp_in_ms(),
        error=error if outcome is SyncRunOutcome.FAILED else unread,
        skip_code=skip_code,
        started_by=started_by,
    )
    progress.close()
    failure = (
        json.dumps({**(error or {"code": "unknown"}), "runId": progress.run_id, "at": entry["finishedAt"]})
        if outcome is SyncRunOutcome.FAILED
        else None
    )
    if stored_runs is HISTORY_UNREAD:
        return {ConnectorStateKeys.SYNC_PROGRESS: None}
    return {
        ConnectorStateKeys.SYNC_PROGRESS: None,
        ConnectorStateKeys.SYNC_RUNS: merged_run_history(stored_runs, entry),
        # A stopped or skipped run says nothing about whether the source works,
        # so only a run that reached the end clears the last failure.
        **(
            {ConnectorStateKeys.LAST_SYNC_ERROR: failure}
            if outcome in (SyncRunOutcome.FAILED, SyncRunOutcome.SUCCEEDED, SyncRunOutcome.PARTIAL)
            else {}
        ),
    }


async def _finalize_with_history(
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    connector_id: str,
    stored_runs: object,
    record_for: Callable[[object], dict[str, object]],
    finalize: Callable[..., Awaitable[None]],
) -> None:
    """Build the run's closing fields, then finalize; inside the shielded cleanup task.

    The history re-read happens here, not in the sync task, so a second cancel
    aimed at the sync task cannot skip the IDLE write or the lease release.
    """
    if stored_runs is HISTORY_UNREAD:
        stored_runs = await _read_history_again(graph_provider, logger, connector_id)
    await finalize(run_record=record_for(stored_runs))


async def _read_history_again(
    graph_provider: IGraphDBProvider, logger: logging.Logger, connector_id: str
) -> object:
    """One more try at the stored runs, for a run whose start-of-run read failed."""
    try:
        doc = await asyncio.wait_for(
            graph_provider.get_document(document_key=connector_id, collection=CollectionNames.APPS.value),
            _HISTORY_REREAD_TIMEOUT_S,
        )
    except Exception as e:
        logger.warning(f"Could not read sync history for {connector_id}: {e}")
        return HISTORY_UNREAD
    return HISTORY_UNREAD if doc is None else doc.get(ConnectorStateKeys.SYNC_RUNS)


async def record_failed_start(
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    connector_id: str,
    error: BaseException | None,
    *,
    trigger: str,
) -> None:
    """Record a sync that never began because the connector could not start.

    No run starts, so nothing else tells the card: it would keep showing the
    last good run, or "not synced yet", while an expired sign-in fails every
    sync. The same failure again replaces its entry rather than pushing real
    runs out of the history. ``error`` is what ``init`` raised, or None when
    it returned False. Never raises.
    """
    try:
        doc = await graph_provider.get_document(document_key=connector_id, collection=CollectionNames.APPS.value)
        status = (doc or {}).get("status")
        # A run in progress, or a connector being removed, says more than this does.
        if not doc or status in (AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value, "DELETING"):
            return
        stored_runs = doc.get(ConnectorStateKeys.SYNC_RUNS)
        failure = (
            classify_sync_error(error)
            if error is not None
            else {"code": SyncErrorCode.UNKNOWN.value, "detail": None}
        )
        latest = next(iter(parse_run_history(stored_runs)), {})
        repeat = (
            latest.get("outcome") == SyncRunOutcome.FAILED.value
            and (latest.get("error") or {}).get("code") == failure["code"]
            and not (latest.get("counts") or {}).get("found")
        )
        progress = SyncProgress(
            connector_id=connector_id,
            run_id=str(latest.get("runId")) if repeat and latest.get("runId") else str(uuid4()),
            full=False,
            trigger=SyncTrigger.parse(trigger),
        )
        record = _run_record(
            progress, SyncRunOutcome.FAILED, stored_runs, error=failure, skip_code=None, started_by=None
        )
        # Matched on the history read above, so a run that finished meanwhile is not overwritten.
        await graph_provider.update_node_fields_if_match(
            connector_id,
            CollectionNames.APPS.value,
            record,
            {"status": status, ConnectorStateKeys.SYNC_RUNS: stored_runs},
        )
    except Exception as e:
        logger.warning(f"Could not record the failed start of {connector_id}: {e}")


async def _mark_first_sync(
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    connector_id: str,
    doc: dict | None,
) -> None:
    """Flag a connector whose content has never been searchable, so people hear when it is.

    Decided at the start of a run, from the doc read just before. A connector
    that has finished a run before, or already has indexed content, is not
    new: lastSyncFinishedAtTimestamp only exists since October 2026, so the
    indexed-content check is what keeps installs upgraded from older versions
    from announcing every connector they already have.
    """
    if not doc or doc.get(ConnectorStateKeys.AWAITING_FIRST_SYNC) or doc.get(ConnectorStateKeys.READY_AT):
        return
    if doc.get(ConnectorStateKeys.LAST_SYNC_FINISHED_AT):
        return
    if doc.get("type") == Connectors.KNOWLEDGE_BASE.value:
        return
    try:
        if await graph_provider.has_records_indexed_since(connector_id, 0):
            return
        await graph_provider.update_node(
            connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.AWAITING_FIRST_SYNC: True}
        )
    except Exception as e:
        logger.debug(f"Could not mark the first sync of {connector_id}: {e}")
def _access_gate(connector: "BaseConnector") -> DataSourceEntitiesProcessor | None:
    """The connector's processor, which holds the licence gate; None for a connector without one."""
    gate = getattr(connector, "data_entities_processor", None)
    return gate if isinstance(gate, DataSourceEntitiesProcessor) else None


async def _lift_access_limit(
    connector: "BaseConnector",
    processor: DataSourceEntitiesProcessor,
    connector_id: str,
    graph_provider: IGraphDBProvider,
    seen: FullSyncSeen,
    logger: logging.Logger,
    ended: Callable[[], bool] = lambda: False,
) -> bool | None:
    """After a full sync with a licence that accounted for the access of everything it holds (``_reads_whole_source``), so
    the limit set while the connector was unlicensed goes, and its type's permission model comes back. Not after one
    that kept stored access it could not read (``access_kept_unread``, or the connector's own ``kept_unread_access`` for
    grants kept on something it did write). A failure is
    logged: the limit stays, and the next sync owes another full sync (``apply_licence_gate``).
    ``ended``: the run was stopped or lost its lease; it lifts nothing then, and owes a full sync that does.
    Returns True once lifted, False when the source was not read whole, None when anything else kept the limit."""
    coverage = _full_sync_coverage(connector, seen)
    if not coverage.complete:
        return False
    if not _reads_whole_source(coverage):
        # A record the source no longer lists kept grants this run did not rewrite.
        return False
    # Access it kept without reading it may be access the source has since withdrawn.
    if getattr(connector, "kept_unread_access", False) is True:
        logger.warning("The access limit stays: the full sync kept stored access it could not read")
        return False
    try:
        held = await access_kept_unread(graph_provider, seen, settles_shares=settles_shares(connector))
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="access_kept_unread")
        return None
    if held:
        logger.warning(
            "The access limit stays: the full sync kept the stored access of %d item(s) it could not read, such as %s",
            sum(map(len, held.values())), ", ".join([f"{c}/{key}" for c, keys in held.items() for key in keys[:5]][:5]),
        )
        seen.memo[ACCESS_LIMIT_HELD] = {collection: len(keys) for collection, keys in held.items()}
        return False
    # A record outside the date window, or kept as stored, has shares this run did not read: confirmed with the source, or dropped.
    if not await settle_shares_outside_window(connector, connector_id, graph_provider, seen, coverage, logger):
        return False
    if ended():
        return None
    from app.connectors.core.registry.connector_registry import ConnectorRegistry

    metadata = getattr(type(connector), "_connector_metadata", None) or {}
    try:
        if await processor.lift_access_limit(connector_id, PermissionModel(ConnectorRegistry._permission_model_for(metadata))):
            logger.info("Full sync with a licence finished: the connector's access limit is lifted")
            return True
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="lift_access_limit")
    return None


async def _note_access_limit_kept(
    graph_provider: IGraphDBProvider, connector_id: str, logger: logging.Logger, held: dict[str, int] | None = None,
) -> None:
    """Keep on the connector that a full sync with a licence ended and left it limited, for its card
    (``access_limit_kept_item``) and the licence page. In a field of its own, so no later run or save that writes the
    action items takes it away; lifting the limit does (``set_app_access_limit``). ``held``: how many nodes of each
    collection kept access the sync could not read, when that is why."""
    logger.warning("The connector stays limited: its full sync did not read the whole source")
    try:
        ensure_written(
            await graph_provider.update_node(
                connector_id, CollectionNames.APPS.value, {
                    ConnectorStateKeys.ACCESS_LIMIT_KEPT: True,
                    ConnectorStateKeys.ACCESS_LIMIT_HELD_BY: json.dumps(held) if held else None,
                },
            ),
            f"why connector {connector_id} stays limited",
        )
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="access_limit_note")


async def _failed_syncs_in_a_row(
    graph_provider: IGraphDBProvider, logger: logging.Logger, connector_id: str, outcome: SyncRunOutcome | None,
) -> int | None:
    """The count to store with this run's outcome, or None to leave the stored one (also when it cannot be read)."""
    if outcome is None:
        return None
    if outcome is not SyncRunOutcome.FAILED:
        return next_streak(None, outcome)
    try:
        read = graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        app = await asyncio.wait_for(read, _NOTICE_TIMEOUT_S) or {}
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="failed_syncs_read")
        return None
    return next_streak(app.get(ConnectorStateKeys.FAILED_SYNCS_IN_A_ROW), outcome)


def _is_incomplete(error: BaseException) -> bool:
    # The connectors' own types (IncompleteSyncError, SyncIncompleteError, DriveSyncIncomplete, ...) share only the name.
    return any("Incomplete" in cls.__name__ for cls in type(error).__mro__)


def _failure_class(error: BaseException) -> str:
    """The class of what ended a sync, for its log line, its event and its level alike."""
    return error_class.google_sign_in_class(error) or error_class.classify_error(error)


async def _incomplete_sync_level(
    graph_provider: IGraphDBProvider, logger: logging.Logger, connector_id: str, error: BaseException,
    outcome: SyncRunOutcome,
) -> tuple[int | None, int | None]:
    """A sync that wrote what it could but skipped part of the source: WARNING, and ERROR from the
    ``MAIL_AFTER_FAILED_SYNCS``-th failed run in a row (when its owner is mailed too). None leaves the class's level: any
    other failure, a class that is not an ERROR anyway, or one a connector stamped (SharePoint's ``internal`` stays ours).
    Returned with the count it was read from, for the finalizer to store: a run that cannot be counted stays an ERROR."""
    if not _is_incomplete(error) or error_class.is_stamped(error):
        return None, None
    if error_class.level_for(_failure_class(error)) < logging.ERROR:
        return None, None
    streak = await _failed_syncs_in_a_row(graph_provider, logger, connector_id, outcome)
    return logging.ERROR if streak is None or streak >= MAIL_AFTER_FAILED_SYNCS else logging.WARNING, streak


async def _finish_then_finalize(
    on_finished: Callable[[str | None], Awaitable[None]] | None,
    failure_reason: str | None,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    connector_id: str,
    *finalize_args: Any,  # noqa: ANN401 - passed through to _finalize unchanged
    **finalize_kwargs: Any,  # noqa: ANN401 - passed through to _finalize unchanged
) -> None:
    # Ahead of _finalize: that releases the lease and re-issues a pending
    # resync, which must already see what the caller records about this run.
    try:
        if on_finished is not None:
            try:
                await on_finished(failure_reason)
            except Exception as e:
                error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="completion_hook")
    finally:
        # A hook that is itself cancelled must not leave the connector SYNCING and its lease held.
        await _finalize(graph_provider, logger, connector_id, *finalize_args, **finalize_kwargs)


async def _note_full_sync_unlinked(connector: "BaseConnector", logger: logging.Logger) -> None:
    """Tell the connector that a full sync of it ran to the end and its unlink ran: every node still linked was written or
    kept as stored by that run. Only here is that known; a connector that keeps evidence of it does so in ``full_sync_unlinked``. Its failure
    is logged and changes nothing the unlink did."""
    hook = getattr(connector, "full_sync_unlinked", None)
    if not callable(hook):
        return
    try:
        noted = hook()
        if inspect.isawaitable(noted):
            await noted
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="full_sync_unlinked")


def _run_outcome(
    *, stopped: bool, failed: bool, skipped: bool, finished: bool, lost: bool, partial: bool
) -> SyncRunOutcome:
    # A lost lease ends _run_until_aborted without raising, so `finished` is set: the run was still cut short.
    if stopped or lost:
        return SyncRunOutcome.STOPPED
    if failed:
        return SyncRunOutcome.FAILED
    if skipped:
        return SyncRunOutcome.SKIPPED
    # Only a BaseException other than CancelledError (SystemExit) leaves every flag unset.
    if not finished:
        return SyncRunOutcome.STOPPED
    return SyncRunOutcome.PARTIAL if partial else SyncRunOutcome.SUCCEEDED


def _stop_cause(lease: SyncLease | None, coordinator: SyncCoordinator | None, *, lost: bool) -> str:
    """Why a stopped run stopped, for its sync_run.end line."""
    if lost:
        return "lease_lost"
    if lease is not None and lease.stop_requested.is_set():
        return "requested"
    if getattr(coordinator, "shutting_down", False) is True:
        return "shutdown"
    return "cancelled"


_START_STATUS_TRIES = 3

#: A run that could not record its start re-issues its served request at most this often per connector.
_START_FAILED_REISSUE_EVERY_S = 600.0
_START_FAILED_REISSUED_AT: dict[str, float] = {}


def _may_reissue_after_failed_start(connector_id: str) -> bool:
    now = time.monotonic()
    last = _START_FAILED_REISSUED_AT.get(connector_id)
    if last is not None and now - last < _START_FAILED_REISSUE_EVERY_S:
        return False
    _START_FAILED_REISSUED_AT[connector_id] = now
    return True


def _connector_label(connector: "BaseConnector") -> str:
    """The connector's name in the sync events. Some connectors hold the enum member, others (GitHub, GitLab) its text."""
    name = getattr(connector, "connector_name", None)
    label = getattr(name, "value", name)
    return label if isinstance(label, str) and label else "unknown"


def _announce_sync_end(
    connector: "BaseConnector", connector_id: str, sync_type: str, outcome: SyncRunOutcome, *,
    seconds: float, stats: SyncRunStats, error: BaseException | None,
) -> None:
    """Announce how a sync run ended; a run the connector declined to start is not one."""
    if outcome is SyncRunOutcome.SKIPPED or not platform_events.has_listeners("connector.sync.completed"):
        return
    failed = outcome in (SyncRunOutcome.FAILED, SyncRunOutcome.STOPPED)
    platform_events.emit(
        "connector.sync.completed",
        org_id=getattr(getattr(connector, "data_entities_processor", None), "org_id", None),
        connector=_connector_label(connector),
        connector_id=connector_id,
        sync_kind=sync_type,
        outcome="failure" if failed else "partial" if outcome is SyncRunOutcome.PARTIAL else "success",
        duration_seconds=seconds,
        records_created=stats.records[RecordOutcome.NEW],
        records_updated=stats.records[RecordOutcome.UPDATED],
        records_deleted=stats.records[RecordOutcome.DELETED],
        error_class=(_failure_class(error) if error is not None else "cancelled") if failed else None,
        request_id=current_request_id(),
    )


# On the first start of a version with licences, syncs can start before the backend's first licence check.
_LICENCE_ANSWER_TRIES = 24
_LICENCE_ANSWER_WAIT_S = 5.0


async def _licence_gate_once_checked(
    gate: DataSourceEntitiesProcessor, connector_id: str, lease: SyncLease | None, *, full_sync: bool, can_lift: bool
) -> bool:
    """``apply_licence_gate``, waiting for the backend's first licence answer unless the run is asked to stop."""
    for _ in range(_LICENCE_ANSWER_TRIES):
        try:
            return await gate.apply_licence_gate(connector_id, full_sync=full_sync, can_lift=can_lift)
        except LicenceNotCheckedError:
            if lease is not None and (lease.stop_requested.is_set() or lease.lost.is_set()):
                raise
        await asyncio.sleep(_LICENCE_ANSWER_WAIT_S)
    return await gate.apply_licence_gate(connector_id, full_sync=full_sync, can_lift=can_lift)


async def _row_before_start(graph_provider: IGraphDBProvider, logger: logging.Logger, connector_id: str) -> dict[str, Any]:
    """The connector's row, or an empty one when it cannot be read: the start then clears no request, at worst one more run."""
    try:
        row = await graph_provider.get_document(
            document_key=connector_id, collection=CollectionNames.APPS.value, raise_on_error=True
        )
    except Exception as e:
        error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="read_pending_resync")
        return {}
    return row if isinstance(row, dict) else {}


async def run_sync_task(
    connector: "BaseConnector",
    connector_id: str,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    *,
    start_status: str = AppStatus.SYNCING.value,
    lease: SyncLease | None = None,
    coordinator: SyncCoordinator | None = None,
    close_connector: bool = False,
    resync_spec: object | None = None,
    trigger: str | None = None,
    started_by: str | None = None,
    on_finished: Callable[[str | None], Awaitable[None]] | None = None,
    sync_points_reset: bool = True,
) -> None:
    """``on_finished`` is awaited once the run ends, with None after a run that succeeded, or a short reason:
    why a stopped run stopped ("lease_lost", "requested", "shutdown", "cancelled"), the skip code, or "sync failed"."""
    start = time.monotonic()
    stopped = False
    failed = False
    finished = False
    unlink_failed = False
    source_read_in_part = False
    skipped_code: str | None = None
    error_detail: dict[str, object] | None = None
    full_sync = start_status == AppStatus.FULL_SYNCING.value
    processor, seen = None, None
    scope_generation: int | None = None
    stored_runs: object = HISTORY_UNREAD
    run_mark: dict[str, Any] = {"status": start_status}
    progress_writer: asyncio.Task | None = None
    progress_done = asyncio.Event()
    start_failed = False
    run_started_at: int | None = None
    request_cleared = False
    heartbeat_done = asyncio.Event()
    superseded = False
    run_task = asyncio.current_task()

    def stop_superseded_run() -> None:
        # The connector is another run's now: abort this one, and its finalizer writes no status over the other's.
        nonlocal superseded
        superseded = True
        if lease is not None:
            lease.lost.set()
        elif run_task is not None:
            run_task.cancel()

    # One id per run, stamped on every record-event this sync publishes so
    # downstream processing can be correlated back to the run.
    run_sync_id = str(uuid4())
    run_sync_token = set_run_sync_id(run_sync_id)
    progress = SyncProgress(
        connector_id=connector_id,
        run_id=run_sync_id,
        full=full_sync,
        trigger=SyncTrigger.parse(trigger),
    )
    progress_token = set_current_sync_progress(progress)
    # A permission write the run skips keeps it skipping to its end, whatever overlaps it (a reindex, say).
    skip_scope_token = open_permission_skip_scope()
    run_stats = SyncRunStats()
    run_stats_token = bind_run_stats(run_stats)
    timeout_budget_token = bind_timeout_budget(GraphTimeoutBudget())
    # On every line of the run: the connector's, the processor's and the finalizer task's (it copies the context).
    fields_token = bind_log_fields(run_id=run_sync_id, connector_id=connector_id)
    sync_type = "full" if full_sync else "incremental"
    log_event(logger, "sync_run.start", sync_type=sync_type)
    error: Exception | None = None
    try:
        # Inside the try: if it raised before it, the finalizer below would never
        # write IDLE or release the lease.
        scope_generation = await _kh_scope_begin(graph_provider, logger, connector_id)
        # A cached connector still holds the last run's summary until run_sync starts;
        # a stop before then must not file it under this run.
        connector.last_sync_summary = None
        connector.last_action_items = None
        connector.last_permission_warnings = None
        if full_sync:
            processor, seen = _begin_full_sync_run(connector, connector_id)
        # Until this lands the connector is still served from its stamps (`app_is_served`), and the grants this run writes are hidden from it.
        # Required: the start time is how a reindex in any process sees this run (`unless_synced_since`); a run it cannot see could have its
        # newer access overwritten by that reindex, so a run whose start is not recorded does not read the source.
        # The claim store's clock (or this pod's, with no store): "started after this boot" is read on one clock.
        run_started_at = run_start_stamp(connector_id)
        # Read before the start replaces the previous one: a previous start a build without link writes made owes its
        # records a link catch-up (``link_catchup``).
        run_org_id = getattr(getattr(connector, "data_entities_processor", None), "org_id", None)
        link_start = await link_catchup.run_start_fields(graph_provider, run_org_id, connector_id, run_started_at, logger)
        # A resync asked for before this run began is served by it, and cleared by the start write itself: a compare-and-set on
        # the row as read here, so it never clears a request that is not the one read (a full sync asked for since, a peer's
        # catch-up on this very run). A full sync owed to an incremental run keeps its flag: the finalizer re-issues it, and the
        # re-issue merges pendingFullSync and runs full.
        sent = stopping = False
        for attempt in range(_START_STATUS_TRIES):
            try:
                row = await _row_before_start(graph_provider, logger, connector_id)
                if sent and row.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT) == run_started_at:
                    break  # an attempt whose reply was lost did land
                stopping = lease is not None and lease.stop_requested.is_set()
                serves = bool(
                    row.get(ConnectorStateKeys.PENDING_RESYNC)
                    and (full_sync or not row.get(ConnectorStateKeys.PENDING_FULL_SYNC))
                    and not stopping  # flagged after the stop: the finalizer re-issues it
                    # The last attempt leaves the flag alone and compares nothing: one more run rather than none.
                    and attempt + 1 < _START_STATUS_TRIES
                )
                request_cleared = request_cleared or serves
                # A repeat that cannot see whether the last one landed leaves pendingFullSync too: it may be a newer request's.
                clears_full = full_sync and not (sent and not row)
                sent = True
                if await write_app_status(
                    graph_provider, logger, connector_id, start_status,
                    full_sync_started=clears_full, run_started=True, serves_request_on=row if serves else None, stop_requested=stopping,
                    raise_on_error=True, at_ms=run_started_at, start_fields=link_start.fields,
                ):
                    break
                continue  # the row changed since it was read: decide again on what it shows now
            except Exception as e:
                start_error = e
            if attempt + 1 < _START_STATUS_TRIES:
                await asyncio.sleep(attempt + 1)
        else:
            not_recorded = SyncStartNotRecorded(f"the {start_status} status of connector {connector_id} could not be written; the run does not start")
            not_recorded.__cause__ = start_error
            # A store that refuses every write to this app document (an apps schema that no longer matches it) stops every run,
            # and the finalizer's write may fail the same way: this line and the counter are what show it.
            error_class.log_failure(
                logger, "sync_step.failed", not_recorded, level=logging.ERROR, step="start_status_write",
                hint="every write to this connector's app document fails: re-run the schema migration or fix the document",
            )
            platform_events.emit("connector.sync.start_not_recorded", connector=_connector_label(connector))
            connector.last_sync_summary = {"stopReason": "start_not_recorded"}
            start_failed = True
            raise not_recorded
        if not stopping:  # else the start write carried the mark
            await mark_if_stopped(graph_provider, logger, connector_id, lease)
        if link_start.owes:
            await link_catchup.flag_org_after_start(graph_provider, run_org_id, logger)
        heartbeat = spawn_in_request(
            _touch_while_running(
                graph_provider, connector_id, run_started_at, start_status, heartbeat_done, stop_superseded_run, logger,
            ),
            name="sync_heartbeat",
        )
        _heartbeats.add(heartbeat)
        heartbeat.add_done_callback(_heartbeats.discard)
        # Each run states what this build writes, so a reader never judges records by an older build's declaration.
        await publish_connector_declaration(connector, graph_provider)
        try:
            doc = await graph_provider.get_document(
                document_key=connector_id, collection=CollectionNames.APPS.value
            )
            if doc is not None:
                stored_runs = doc.get(ConnectorStateKeys.SYNC_RUNS)
                if doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT) is not None:
                    run_mark[ConnectorStateKeys.LAST_SYNC_STARTED_AT] = doc[ConnectorStateKeys.LAST_SYNC_STARTED_AT]
            await _mark_first_sync(graph_provider, logger, connector_id, doc)
        except Exception as e:
            error_class.log_failure(logger, "sync_step.failed", e, level=logging.WARNING, step="clear_pending_resync")
        progress_writer = spawn_in_request(
            _write_progress_while_running(graph_provider, logger, connector_id, progress, lease, run_mark, progress_done),
            name=f"sync_progress_{connector_id}",
        )
        # The licence gate, before the source is read: raises (the run does not start) when it cannot be applied.
        gate = _access_gate(connector)
        if gate is not None:
            try:
                can_lift = _reads_whole_source(_full_sync_coverage(connector))
            except Exception:  # read again after the run, where it decides; here it only spares futile full syncs
                can_lift = True
            lifts_limit = await _licence_gate_once_checked(
                gate, connector_id, lease, full_sync=full_sync, can_lift=can_lift
            )
        else:
            lifts_limit = False
        incomplete: IncompleteSyncError | None = None
        try:
            # Sync spends the vendor budget its org's agents share, behind their interactive calls (G-31).
            with budget_scope(getattr(connector, "rate_budget", None), RatePriority.SYNC):
                if lease is None:
                    await _run_sync_alone(connector, connector_id)
                else:
                    await _run_until_aborted(connector, lease)
        except IncompleteSyncError as exc:
            # It ran to the end and kept what it could not read as stored, so the removal below is still safe;
            # the run fails after it.
            incomplete = exc
        finished = True
        # Only for a sync that ran to the end: one cut off partway saw only part
        # of the source, and everything it had not reached keeps its links.
        if seen is not None and not (
            lease is not None and (lease.stop_requested.is_set() or lease.lost.is_set())
        ):
            progress.enter_phase(SyncPhase.FINISHING)
            if sync_points_reset:
                unlink_failed = not await _unlink_what_full_sync_missed(
                    connector, connector_id, graph_provider, logger, seen
                )
                # Not after one that wrote nothing: that most likely failed without saying so.
                # Nor when the run was stopped or lost its lease during the removal: it is not recorded as finished.
                ended = lambda: lease is not None and (lease.stop_requested.is_set() or lease.lost.is_set())  # noqa: E731
                if lifts_limit and not ended():
                    lifted = None if _full_sync_coverage(connector, seen).complete and incomplete is None and seen.count() else False
                    if lifted is None and not unlink_failed:
                        lifted = await _lift_access_limit(connector, gate, connector_id, graph_provider, seen, logger, ended)
                    # Not while the retry this run owes may still lift it, nor once it was stopped: it owes a full sync.
                    if lifted is False and not unlink_failed and not ended():
                        await _note_access_limit_kept(
                            graph_provider, connector_id, logger, seen.memo.get(ACCESS_LIMIT_HELD))
            else:
                # Also leaves the access limit on: the full sync it owes is the one that lifts it.
                logger.warning(
                    "Full sync could not reset the connector's sync points; nothing it did not see is unlinked, and a full sync is owed"
                )
            # Also when no full sync is owed for it: on a retry that skipped the same part again, or when every bucket was refused.
            coverage = _full_sync_coverage(connector, seen)
            source_read_in_part = not coverage.complete or coverage.read_failed is True
        elif seen is None:
            # A quick sync too: one that could not read part of the source must not be shown as up to date.
            coverage = _full_sync_coverage(connector)
            source_read_in_part = not coverage.complete if coverage.read_failed is None else coverage.read_failed
        if not (lease is not None and (lease.stop_requested.is_set() or lease.lost.is_set())):
            # Version times still owed are read after every sync, within their own budget; this never fails the run.
            # Under the sync's lease: once it is lost or a stop is asked, no further read is made.
            version_times = await run_version_times(
                connector, connector_id, graph_provider,
                should_stop=lambda: lease is not None and (lease.stop_requested.is_set() or lease.lost.is_set()),
            )
            if version_times is not None:
                summary = getattr(connector, "last_sync_summary", None)
                summary = summary if isinstance(summary, dict) else {}
                connector.last_sync_summary = {**summary, "versionTimes": version_times}
            # One person node per account of an identity namespace; never fails the run.
            await run_people_merge(
                connector, graph_provider, run_org_id,
                should_stop=lambda: lease is not None and (lease.stop_requested.is_set() or lease.lost.is_set()),
            )
        if incomplete is not None:
            raise incomplete
    except asyncio.CancelledError:
        stopped = True
        raise
    except ConnectorSyncSkippedError as exc:
        # Not a crash: the connector declined to run (e.g. Local FS with no
        # desktop connected). Logged only; the UI reads live presence.
        skipped_code = exc.code
    except Exception as exc:
        failed = True
        error = exc
        error_detail = classify_sync_error(exc)
        raise
    finally:
        if progress_writer is not None:
            # Waited for, briefly: a snapshot write landing after the IDLE write
            # below would leave a live-looking run on an idle connector. Readers
            # ignore a snapshot on an idle connector too, so a write that
            # outlives this wait is harmless. Asked to end, not cancelled: a run of a
            # few milliseconds ends while its first write is in flight, and a cancel
            # there makes the Neo4j driver close the connection, which the server
            # logs as an error.
            progress_done.set()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait({progress_writer}, timeout=_PROGRESS_WRITER_STOP_TIMEOUT_S)
            progress_writer.cancel()  # the store did not answer in time; does nothing to one that ended
        # Not awaited: a second cancel during that wait would skip the finalizer below. The heartbeat ends on its own.
        heartbeat_done.set()
        if seen is not None:
            try:
                processor.end_full_sync_run(connector_id, seen)
            except Exception as e:
                # Logged, not raised: the finalizer below must still run.
                error_class.log_failure(logger, "sync_step.failed", e, level=logging.ERROR, step="full_sync_tracking")
        reset_run_sync_id(run_sync_token)
        reset_current_sync_progress(progress_token)
        close_permission_skip_scope(skip_scope_token)
        # Before the finalizer task copies the context: its writes are not the run's.
        reset_run_stats(run_stats_token)
        reset_timeout_budget(timeout_budget_token)
        # A stop that arrives through the lease ends _run_until_aborted without
        # raising, so it has to be read here or it would log as a clean finish.
        if lease is not None and lease.stop_requested.is_set():
            stopped = True
        lease_lost = superseded or (lease is not None and lease.lost.is_set())
        # A stop or a lost lease returns from _run_until_aborted without
        # raising, so `finished` alone would call that run complete.
        # A failed unlink owes one too: what the sync did not see is
        # still linked, revoked access included.
        full_sync_cut_short = full_sync and (
            not finished or stopped or unlink_failed or lease_lost or not sync_points_reset
        )
        outcome = _run_outcome(
            stopped=stopped, failed=failed, skipped=skipped_code is not None, finished=finished, lost=lease_lost,
            partial=full_sync_cut_short or source_read_in_part or run_stats.parts_unread > 0,
        )
        record_for = functools.partial(
            _run_record, progress, outcome, error=error_detail, skip_code=skipped_code, started_by=started_by,
            unread=_left_unread(connector) if outcome is SyncRunOutcome.PARTIAL else None,
        )
        stop_cause = _stop_cause(lease, coordinator, lost=lease_lost) if outcome is SyncRunOutcome.STOPPED else None
        end_fields: dict[str, Any] = {
            "sync_type": sync_type,
            "duration_ms": int((time.monotonic() - start) * 1000),
            # The next sync of this connector runs in full.
            "full_sync_cut_short": full_sync_cut_short or None,
            **run_stats.end_fields(),
        }
        _announce_sync_end(
            connector, connector_id, sync_type, outcome,
            seconds=time.monotonic() - start, stats=run_stats, error=error,
        )
        # The run's one failure line; the task manager then logs the same exception at DEBUG.
        cancelled_while_ending = False
        streak: int | None = None
        if error is not None:
            try:
                level, streak = await _incomplete_sync_level(graph_provider, logger, connector_id, error, outcome)
            except asyncio.CancelledError:
                # A cancel here must not skip the finalizer below (the coordinator's slot, the lease, the IDLE write):
                # log at the class's own level and pass the cancel on once the cleanup has run.
                level, cancelled_while_ending = None, True
            error_class.log_failure(
                logger, "sync_run.end", error, level=level, error_class=_failure_class(error), reason=stop_cause, **end_fields,
            )
        elif outcome is SyncRunOutcome.STOPPED:
            log_event(
                logger, "sync_run.end", level=logging.WARNING if lease_lost else logging.INFO,
                outcome="failure", error_class="cancelled", reason=stop_cause, **end_fields,
            )
        elif outcome is SyncRunOutcome.SKIPPED:
            log_event(logger, "sync_run.end", outcome="skipped", reason=skipped_code, **end_fields)
        else:
            partial = outcome is SyncRunOutcome.PARTIAL
            log_event(
                logger, "sync_run.end",
                level=logging.WARNING if full_sync_cut_short or run_stats.parts_failed or run_stats.parts_unread else logging.INFO,
                outcome="partial" if partial else "success", **end_fields,
            )
        # Run the finalizer as its own task: a second cancel (another stop
        # request, appDisabled, shutdown) aimed at this task must not be able to
        # kill the IDLE write and leave the connector stuck SYNCING, nor skip
        # the lease release and leave it un-startable for a full TTL.
        # From the outcome, as the end line and the finalizer read it: a lost lease ends the run without raising.
        failure_reason = {
            SyncRunOutcome.SUCCEEDED: None,
            SyncRunOutcome.PARTIAL: None,
            SyncRunOutcome.SKIPPED: skipped_code,
            SyncRunOutcome.FAILED: "sync failed",
        }.get(outcome, stop_cause)
        cleanup = asyncio.get_running_loop().create_task(
            _finalize_with_history(
                graph_provider,
                logger,
                connector_id,
                stored_runs,
                record_for,
                finalize=functools.partial(
                    _finish_then_finalize,
                    on_finished,
                    failure_reason,
                    graph_provider,
                    logger,
                    connector_id,
                    lease,
                    coordinator,
                    connector if close_connector else None,
                    # Re-issued even after a stop: /sync/stop clears the flags before
                    # it stops anything, so a request still flagged now arrived after
                    # the stop -- a re-enable, say -- and dropping it left the
                    # connector enabled and never synced. After a run that could not record its start: at most once in
                    # ``_START_FAILED_REISSUE_EVERY_S`` per connector (a store that refuses the app document's writes would fail the re-issued run
                    # the same way, seconds later, for as long as it does; a start whose replies were all lost has nothing wrong, and a
                    # connector with no schedule would otherwise keep the request until its next boot or manual run).
                    None if start_failed and not _may_reissue_after_failed_start(connector_id) else resync_spec,
                    # Derived here, not in _finalize: that only receives the
                    # connector when it is also responsible for closing it.
                    getattr(
                        getattr(connector, "data_entities_processor", None), "org_id", None
                    ),
                    outcome=outcome,
                    access_gate=_access_gate(connector),
                    notice_connector=connector,
                    summary=(
                        _failed_run_summary(connector, error) if error is not None
                        else getattr(connector, "last_sync_summary", None)
                    ),
                    action_items=getattr(connector, "last_action_items", None),
                    permission_warnings=getattr(connector, "last_permission_warnings", None),
                    full_sync_cut_short=full_sync_cut_short,
                    # Cut short by the shutdown itself. A stop someone asked for
                    # (stop_requested, which also covers one still winding down when
                    # the shutdown arrived) and a run that raised are not: neither
                    # should start again on its own at the next boot.
                    # And a full sync the backend never gave a licence answer for: a MANUAL connector has no next run to
                    # make it good, so it is re-issued (each try waits _LICENCE_ANSWER_TRIES before it fails).
                    full_sync_still_requested=(
                        (
                            (stopped and not failed and getattr(coordinator, "shutting_down", False) is True)
                            or (full_sync and isinstance(error, LicenceNotCheckedError))
                        )
                        and not (lease is not None and lease.stop_requested.is_set())
                    ),
                    scope_generation=scope_generation,
                    # A stopped sync is being replaced, or its connector disabled: it ends
                    # only its own mark, and the replacement or the scope keeper stamps.
                    stamp_scopes=not stopped,
                    superseded=superseded,
                    streak=streak,
                    run_started_at=run_started_at,
                    # A stop cancelled the request with the run.
                    unserved_start=(
                        run_started_at
                        if start_failed and request_cleared and not (lease is not None and lease.stop_requested.is_set())
                        else None
                    ),
                ),
            ),
            name=f"sync_cleanup_{connector_id}",
        )
        _cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(_cleanup_tasks.discard)
        # shield: cancelling this task cancels whatever it awaits
        # (Task._fut_waiter), so a bare `await cleanup` would let a second
        # cancel kill the cleanup itself. Shielded, the cancel interrupts
        # only this await and the cleanup runs to completion on the loop.
        try:
            await asyncio.shield(cleanup)
        finally:
            # After the cleanup task copied the context, so its lines keep the run's fields.
            reset_log_fields(fields_token)
            if outcome in (SyncRunOutcome.SUCCEEDED, SyncRunOutcome.PARTIAL):
                check_roles_after_sync(
                    graph_provider, getattr(getattr(connector, "data_entities_processor", None), "org_id", None), connector_id,
                )
        if cancelled_while_ending:
            raise asyncio.CancelledError
