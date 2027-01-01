"""Generic Event Service for handling connector-specific events"""

import asyncio
import contextlib
import hashlib
import logging
import os
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, cast
from uuid import uuid4
from weakref import WeakValueDictionary

from dependency_injector import providers

from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    AppStatus,
    CollectionNames,
    Connectors,
    ProgressStatus,
)
from app.connectors.core.base.connector.connector_service import (
    BaseConnector,
    connector_sync_lock,
    dispose_connector,
    init_connector,
)
from app.connectors.core.base.connector.instance_lock import connector_init_lock
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    priority_reindex,
    unless_synced_since,
)
from app.connectors.core.base.data_processor.storage_cleanup import (
    StorageCleanupHelper,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.registry.filters import read_saved_filters
from app.connectors.core.registry.folder_id_scope import remove_contents_first
from app.connectors.core.sync.resume_claim import (
    LIVE_RUN,
    QueueResult,
    begin_licence,
    queue_behind_run,
    redeem_licence,
    release_licence,
)
from app.connectors.core.sync.run_context import (
    permission_skip_scope,
    reindex_withhold_scope,
)
from app.connectors.core.sync.sync_coordinator import (
    Admission,
    SyncCoordinator,
    SyncLease,
    _safe_limit,
    get_coordinator,
    stop_wait_sec,
)
from app.connectors.core.sync.sync_dispatcher import SyncSpec
from app.connectors.core.sync.sync_progress import SyncTrigger
from app.connectors.core.sync.sync_runner import (
    drain_queued_syncs,
    mark_if_stopped,
    resumes_interrupted_full_sync,
    run_sync_task,
)
from app.connectors.core.sync.task_manager import (
    connector_delete_task_manager,
    reindex_task_manager,
)
from app.connectors.services.connector_delete_request import mark_deleting
from app.connectors.services.connector_intents import (
    KEYS,
    exists_in_any_org,
)
from app.connectors.services.conversation_redaction_intents import (
    record_redaction_intent,
    settle_after_delete,
)
from app.connectors.services.delete_notices import DeleteNotices, intent_fields
from app.connectors.services.entity_cleanup_intents import record_pending_entity_cleanup
from app.connectors.services.late_write_sweep import record_pending_late_write_sweep
from app.connectors.services.paid_results_cleanup import connector_record_ids
from app.connectors.services.reindex_force import forced_by_user, user_forced_intent_id
from app.connectors.services.removal_notice import removal_audience, tell_of_removal
from app.connectors.services.storage_release import (
    ASKED,
    DELETE_BEGUN,
    PUT_BACK,
    ROWS_GONE,
    clear_pending_storage_release,
    postpone_storage_release,
    read_pending_storage_release,
    record_pending_storage_release,
    release_connector_storage,
    set_storage_release_state,
)
from app.connectors.services.vector_cleanup_events import (
    build_connector_cleanup_events,
    build_gone_connector_cleanup_events,
    log_cleanup_publish_failure,
)
from app.connectors.sources.custom_source.model import SOURCE_TYPE
from app.connectors.sources.custom_source.removal import record_source_removal
from app.connectors.sources.local_repo.cleanup import remove_mirror
from app.connectors.sources.local_repo.store import LOCAL_REPO_CONNECTOR_NAME
from app.connectors.sources.localKB.handlers.delete_lease import (
    FINISHER_OWNER,
    hold_delete_lease,
)
from app.containers.connector import ConnectorAppContainer
from app.core.org_context import for_org, org_of, peek, spawn_detached
from app.edition_services import (
    get_data_entities_processor_cls,
    sync_executor_enabled,
)
from app.exceptions.non_retryable import NonRetryableError
from app.models.entities import FileRecord, Record
from app.modules.indexing import refresh_intent
from app.modules.indexing.conversation_redaction import connector_container_ids
from app.modules.pipeline.models import RETRYABLE_STAGES, HeadlineField, stage_state_rev
from app.services.cache.invalidation_hooks import (
    notify_connector_deleted,
    notify_principals_changed,
)
from app.services.graph_db.common.cascade_retry import (
    CONNECTOR_DELETE_STATEMENT_SECONDS,
)
from app.services.graph_db.common.utils import (
    NOBODYS_ORG,
    held_by_another_org,
    run_org_from_app_edge,
    runs_for_org,
)
from app.services.graph_db.conditions import EQ, IS_NULL, NOT_NULL, Cond
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.vector_membership_queries import can_use_membership_cleanup
from app.services.messaging.lanes.lifecycle import free_lane_of_deleted_connector
from app.utils import error_class
from app.utils.logging_fields import log_event, log_fields
from app.utils.store_deadline import statement_limit
from app.utils.time_conversion import get_epoch_timestamp_in_ms

# A custom source's name in an event, and as ``_stored_type`` answers it.
_PUSH_CONNECTOR_NAME = SOURCE_TYPE.replace(" ", "").lower()


def _stored_type(connector_doc: dict[str, Any] | None) -> str:
    """The instance's stored type as a registry name ("Google Drive" -> "googledrive"), or ""."""
    return ((connector_doc or {}).get("type") or "").replace(" ", "").lower()


def _over_run(payload: dict[str, Any]) -> tuple[int, int] | None:
    """The running row the event's publisher judged dead (``resumeOverRun``: its start and its last heartbeat), or None."""
    raw = payload.get("resumeOverRun")
    if isinstance(raw, (list, tuple)) and len(raw) == 2 and all(isinstance(v, int) and not isinstance(v, bool) for v in raw):
        return (raw[0], raw[1])
    return None


def _delete_task_key(org_id: str, connector_id: str) -> str:
    return f"{org_id}:{connector_id}"


@contextlib.asynccontextmanager
async def _delete_turn(org_id: str) -> AsyncIterator[None]:
    """Wait for the org's turn, then for a process-wide one, as a code graph build does: an org's queue never holds a
    process-wide turn while it waits on itself."""
    org_turns = _org_delete_turns.setdefault(org_id, asyncio.Semaphore(_DELETES_PER_ORG))
    async with org_turns, _delete_turns:
        yield


# (org, connector) whose delete has put it back and is only finishing.
_restored_here: set[tuple[str, str]] = set()


def delete_runs_here(org_id: str, connector_id: str) -> bool:
    """Whether this process runs the connector's delete, or has it waiting for its turn."""
    return connector_delete_task_manager.is_running(_delete_task_key(org_id, connector_id))


class _DeleteOutcome(Enum):
    ROWS_GONE = "rows_gone"
    NOT_WANTED = "not_wanted"  # finished or put back before, or another org's
    FAILED = "failed"  # put back, or left to the storage-release loop


@dataclass
class _DeleteRun:
    """What one run of a connector's delete carries from step to step."""

    org_id: str
    connector_id: str
    connector_name: str
    payload: dict[str, Any]  # the delete event's; from the storage-release loop only the two ids
    id: str = field(default_factory=lambda: uuid4().hex)
    intent: dict[str, Any] = field(default_factory=dict)
    app: dict[str, Any] | None = None
    elsewhere: bool = False  # gone from this org, but another org holds the id
    recorded: bool = False  # the entity cleanup and the late-write sweep are recorded
    redaction_keys: list[str] = field(default_factory=list)
    cleanup_events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def connector_type(self) -> str | None:
        return (self.app or {}).get("type") or self.intent.get("connectorType") or self.payload.get("connectorType")


def _delete_is_wanted(app: dict[str, Any], intent: dict[str, Any]) -> bool:
    """Whether the connector is still to be deleted. An intent with a state means a confirmed delete, also when a starting
    sync wrote its status over the mark; only a connector that was put back has no status at all."""
    status = app.get("status")
    return status == APP_STATUS_DELETING or (status is not None and intent.get("state") in (ASKED, DELETE_BEGUN))


def _message_timestamp_ms(payload: dict[str, Any]) -> int | None:
    """When the producer stamped this event, if it said.

    Used to tell a stop aimed at *this* request from a stale one left over by a
    previous run: the stop key outlives the sync that prompted it.
    """
    raw = payload.get("createdAtTimestamp")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None



def _running_here(connector_id: str) -> bool:
    """Is a sync for this connector running in *this* process, or a job that holds its sync lock (linking a new user)?

    Deliberately the local question, and deliberately synchronous: its callers
    are protecting an in-process object (a connector's HTTP sessions) from being
    closed underneath a running sync, and some of them are plain `def`s. The
    question that reaches other processes costs a round trip and would answer
    something they are not asking.
    """
    coordinator = get_coordinator()
    return connector_sync_lock(connector_id).locked() or (
        coordinator is not None and coordinator.is_running_here(connector_id)
    )


def _is_folder(record: object) -> bool:
    """Same folder rule the indexing service applies to record events."""
    return (isinstance(record, FileRecord) and record.is_file is False) or (
        getattr(record, "mime_type", None) in FOLDER_MIME_TYPES
    )


def _checks_filters_on_reindex(connector: object) -> bool:
    """Whether the connector's class says which stored records its sync filters leave out."""
    check = getattr(type(connector), "records_outside_sync_filters", None)
    return check is not None and check is not BaseConnector.records_outside_sync_filters


async def _records_in_scope(
    graph_provider: IGraphDBProvider,
    connector: object,
    connector_id: str,
    records: list[Record],
    logger: logging.Logger,
) -> list[Record]:
    """The records the connector's saved sync filters keep. Called before any status is reset; the records they leave
    out are removed instead of reindexed, and the ones the connector cannot place are left as they are.

    The filters are read for each batch, from the saved config and strictly: an instance in a process that has not
    synced holds none, filters may be saved while a reindex runs, and a failed read stops the reindex rather than reading
    as no filters. A connector that does not check its filters gets every record back, and nothing is read.
    """
    if not records or not _checks_filters_on_reindex(connector):
        return records
    # Begun before the classification, and each delete commits only while it holds: a sync started since may have
    # moved a record back into scope.
    async with unless_synced_since(graph_provider, connector_id) as stamp:
        sync_filters, _ = await read_saved_filters(connector.config_service, connector_id, logger)
        check = await connector.records_outside_sync_filters(records, sync_filters)
        if check is None or not (check.outside or check.unsure):
            return records
        outside = [r for r in records if r.id in check.outside]
        held_for_sync = 0
        if outside and stamp.expected is None:
            # A sync already running would refuse every delete: they are left for it.
            held_for_sync = len(outside)
            outside = []
        if outside and (await read_saved_filters(connector.config_service, connector_id, logger))[0] != sync_filters:
            # Saved again since they were classified: the save's own sync removes what the new filters leave out.
            held_for_sync = len(outside)
            outside = []
        # The sync's removal deletes the same way: never a record with anything still stored under it, files first.
        done = await remove_contents_first(
            connector.data_entities_processor, connector_id, sorted(outside, key=_is_folder), logger,
        )
    failed = done.failed
    if stamp.tripped:
        # Every delete after the trip was refused, not failed: the sync that ran places those records.
        held_for_sync += done.failed
        failed = 0
    kept = [r for r in records if r.id not in check.outside and r.id not in check.unsure]
    log_event(
        logger, "reindex.filters_applied", connector_id=connector_id, removed=done.removed,
        kept_back=held_for_sync + done.kept_back, failed=failed,
        unsure=sum(1 for r in records if r.id in check.unsure and r.id not in check.outside),
    )
    return kept


class ReindexBatchesFailed(RuntimeError):
    """A reindex visited every batch, but the connector failed on some of them: the run is reported as failed."""

    def __init__(self, failed_batches: int) -> None:
        super().__init__(f"the connector failed on {failed_batches} reindex batch(es)")
        self.failed_batches = failed_batches


def _reindexing_here(connector_id: str) -> bool:
    prefix = f"reindex:{connector_id}:"
    return any(key.startswith(prefix) for key in reindex_task_manager.active_keys())


def _runs_holding(connector_id: str) -> list[Coroutine[Any, Any, object]]:
    """Waits that end with the local sync and reindexes now running for this connector.

    Captured at eviction so a deferred dispose waits for *those* runs only: a run
    started later under the same id uses the rebuilt instance, not this one.
    """
    coordinator = get_coordinator()
    lease = coordinator.lease_here(connector_id) if coordinator is not None else None
    reindexes = reindex_task_manager.tasks_with_prefix(f"reindex:{connector_id}:")
    runs: list[Coroutine[Any, Any, object]] = [lease.ended.wait()] if lease is not None else []
    if reindexes:
        # asyncio.wait neither raises a task's error nor cancels the task.
        runs.append(asyncio.wait(reindexes))
    return runs


async def _dispose_after(
    runs: list[Coroutine[Any, Any, object]],
    connector_id: str,
    connector: object,
    logger: logging.Logger,
) -> None:
    for run in runs:
        await run
    try:
        await dispose_connector(connector)
        logger.info(f"Cleaned up connector instance {connector_id}")
    except Exception as cleanup_err:
        logger.error(f"Error cleaning up connector {connector_id}: {cleanup_err}")


def _spawn_dispose(connector: object, disposal: Coroutine[Any, Any, None], *, name: str) -> None:
    """Run ``disposal`` of a dropped connector in a task of its own, bound to the connector's organisation: its cleanup
    reads and writes that organisation's settings. Never in the caller's context, which can be another organisation's."""
    org_id = getattr(getattr(connector, "data_entities_processor", None), "org_id", None)

    async def _run() -> None:
        # A connector with no organisation of its own is closed all the same, with none bound.
        bound = for_org(org_id, job="connector_dispose") if isinstance(org_id, str) and org_id else contextlib.nullcontext()
        with bound:
            await disposal

    task = spawn_detached(_run(), name=name)
    _evict_tasks.add(task)
    task.add_done_callback(_evict_tasks.discard)


async def evict_cached_connector(
    container: ConnectorAppContainer,
    connector_id: str,
    logger: logging.Logger,
) -> None:
    """Drop the in-memory connector so the next lookup rebuilds it from current config.

    The entry always goes, but a sync or reindex in this process may still hold
    the instance, so its cleanup() waits until the runs live at eviction end
    rather than closing the client under them.
    """
    if connector_id not in getattr(container, "connectors_map", {}):
        return
    logger.info(f"Removing connector {connector_id} from connectors_map")
    existing_connector = container.connectors_map.pop(connector_id)
    runs = _runs_holding(connector_id)
    if not runs:
        await _dispose_after(runs, connector_id, existing_connector, logger)
        return
    logger.info(f"Disposing connector {connector_id} once its running sync/reindex ends")
    _spawn_dispose(
        existing_connector,
        _dispose_after(runs, connector_id, existing_connector, logger),
        name=f"dispose_connector_{connector_id}",
    )


def connector_cache_max() -> int:
    """How many initialised connectors one process may keep. 0 disables the bound."""
    try:
        return int(os.getenv("CONNECTOR_CACHE_MAX", "50"))
    except ValueError:
        return 50


#: Eviction closes the connector's sessions on the loop; hold a reference so the
#: task is not garbage collected mid-flight.
_evict_tasks: set = set()

# Waits between the tries of one delete run: long enough for a restart of the graph store.
_DELETE_TRY_WAITS_S: tuple[float, ...] = (10.0, 60.0)
# Graph deletes this process runs at once, and per org. Two per org, so a long delete does not hold up the org's others,
# and one more in all, so an org that deletes many does not hold up everybody else's. Few, since each keeps its record ids
# in memory and shares the graph store's transaction memory with everything else.
_DELETES_AT_ONCE = 3
_DELETES_PER_ORG = 2
_delete_turns = asyncio.Semaphore(_DELETES_AT_ONCE)
_org_delete_turns: WeakValueDictionary[str, asyncio.Semaphore] = WeakValueDictionary()

# The sync task writes the app document the moment it starts, the same instant
# the full-sync prep releases its lock, and on ArangoDB one of the two writes
# can lose with a write-write conflict. A lost release left isLocked set after
# the sync ended, so every toggle, filter change and delete answered 409 until
# restart. The other writer is a single-document write; short waits clear it.
_LOCK_RELEASE_RETRIES = 4
_LOCK_RELEASE_RETRY_DELAY = 0.1


# The most record ids one reindex event may name (the file-type re-queue sends a page of them).
MAX_REQUEUE_IDS = 500


class ConnectorCacheMarks(Protocol):
    """What a connector's on-disk cache lets the delete path do: the marks a delete leaves for other processes
    (a tombstone on a shared volume), which must not outlive a delete that was reverted, and the removal of the
    connector's folder and mark once its rows are gone."""

    async def write_delete_marks(self, org_id: str, connector_id: str) -> None: ...

    async def clear_delete_marks(self, org_id: str, connector_id: str) -> None: ...

    async def remove_deleted(self, org_id: str, connector_id: str) -> None: ...


def _same_source_version(read: object, stored: object) -> bool:
    """Whether ``stored`` is still the version of the record a batch read: only a connector's write changes these."""
    return all(
        getattr(read, field, None) == getattr(stored, field, None)
        for field in ("version", "external_revision_id", "source_updated_at")
    )


class EventService:
    """Event service for handling connector-specific events"""

    def __init__(
        self,
        logger: logging.Logger,
        app_container: ConnectorAppContainer,
        graph_provider: IGraphDBProvider,
        cache_marks: ConnectorCacheMarks | None = None,
    ) -> None:
        self.logger = logger
        self.graph_provider = graph_provider
        self.app_container = app_container
        self.cache_marks = cache_marks

    async def _write_cache_marks(self, org_id: str, connector_id: str) -> None:
        """Once a delete is accepted: a mark on the cache's volume that tells a fetch running on another replica to
        stop. Best effort, never fails the delete: the app status says the same, only slower."""
        if self.cache_marks is None:
            return
        try:
            await self.cache_marks.write_delete_marks(org_id, connector_id)
        except Exception as exc:
            self.logger.warning(
                f"Could not write the cache's delete marks for connector {connector_id}: {type(exc).__name__}"
            )

    async def _clear_cache_marks(self, org_id: str, connector_id: str) -> None:
        """After a reverted delete: the connector lives, so a mark that says it is going away is removed. A cache that
        cannot be reached never fails the revert; the sweeper removes a stale mark."""
        if self.cache_marks is None:
            return
        try:
            await self.cache_marks.clear_delete_marks(org_id, connector_id)
        except Exception as exc:
            self.logger.warning(
                f"Could not clear the cache's delete marks for connector {connector_id}: {type(exc).__name__}"
            )

    async def _remove_cache(self, org_id: str, connector_id: str) -> None:
        """Once the rows are gone: the connector's cache folder on this host, then its mark. Best effort: what is in use, or
        a sync that did not stop still needs the mark for, stays for the janitor's ``connectorCacheOrphans``."""
        if self.cache_marks is None:
            return
        try:
            coordinator = get_coordinator()
            if coordinator is not None and not await coordinator.is_running(connector_id):
                await self.cache_marks.remove_deleted(org_id, connector_id)
        except Exception as exc:
            self.logger.warning(f"Could not remove the cache of connector {connector_id}: {type(exc).__name__}")

    async def _update_app_status(
        self,
        connector_id: str,
        *,
        status: str | None = None,
        is_locked: bool | None = None,
    ) -> None:
        """Update app document status and/or isLocked for a connector.

        Pass status (an AppStatus value string) and/or is_locked (bool).
        Omitted arguments (None) are not written to the DB.
        Always sets updatedAtTimestamp.
        """
        payload: dict[str, Any] = {
            "id": connector_id,
            "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
        }
        if status is not None:
            payload["status"] = status
        if is_locked is not None:
            payload["isLocked"] = is_locked
        await self.graph_provider.batch_upsert_nodes(
            [payload], CollectionNames.APPS.value
        )

    async def _release_full_sync_lock(self, connector_id: str) -> bool:
        """Clear isLocked after the full-sync prep; whether it was cleared.

        Only a write-write conflict is retried, and only through ``update_node``
        after a fresh read finds the connector still there and not DELETING.
        The first write is an upsert: replayed after a delete won the conflict
        it would bring the app back as a ghost node, and clearing the lock of a
        connector being deleted drops the guard other routes refuse work on.
        """
        try:
            await self._update_app_status(connector_id, is_locked=False)
            return True
        except Exception as e:
            # `is not True`: a mocked provider answers with a truthy mock.
            if self.graph_provider.is_write_conflict(e) is not True:
                raise
            self.logger.warning(
                f"Lock release for connector {connector_id} collided with another writer; retrying"
            )

        for attempt in range(1, _LOCK_RELEASE_RETRIES + 1):
            await asyncio.sleep(_LOCK_RELEASE_RETRY_DELAY * attempt)
            # raise_on_error: an unreachable graph must not read as "deleted".
            doc = await self.graph_provider.get_document(
                document_key=connector_id,
                collection=CollectionNames.APPS.value,
                raise_on_error=True,
            )
            if not doc or doc.get("status") == "DELETING":
                self.logger.info(
                    f"Not releasing the lock of {connector_id}: it is deleted or being deleted"
                )
                return False
            try:
                return bool(
                    await self.graph_provider.update_node(
                        connector_id,
                        CollectionNames.APPS.value,
                        {"isLocked": False, "updatedAtTimestamp": get_epoch_timestamp_in_ms()},
                    )
                )
            except Exception as e:
                if (
                    attempt == _LOCK_RELEASE_RETRIES
                    or self.graph_provider.is_write_conflict(e) is not True
                ):
                    raise
        return False

    def _get_connector(self, connector_id: str) -> BaseConnector | None:
        """
        Get connector instance from app_container.
        """
        connector_key = f"{connector_id}_connector"

        if hasattr(self.app_container, connector_key):
            return getattr(self.app_container, connector_key)()
        elif hasattr(self.app_container, 'connectors_map'):
            cache = self.app_container.connectors_map
            connector = cache.get(connector_id)
            if connector is not None and isinstance(cache, OrderedDict):
                cache.move_to_end(connector_id)  # keep the bound LRU, not FIFO
            return connector

        return None

    async def _store_connector(self, connector_id: str, connector: BaseConnector) -> None:
        """Store a connector instance, releasing the one it replaces and keeping
        the cache bounded.

        Two leaks meet here. A superseded instance still owns an open HTTP
        connection pool, so dropping the reference without closing it leaks that
        pool for the life of the process. And left unbounded the cache itself
        grows one initialised connector — client sessions, credentials, config —
        for every connector the process has ever synced, since only an explicit
        config change or delete ever pops one. At 120 connectors a worker
        reached 3.2 GB RSS and the cgroup OOM-killed three of four workers
        mid-run, taking throughput from 55 rec/s to 9.
        """
        previous = self._get_connector(connector_id)
        connector_key = f"{connector_id}_connector"
        if hasattr(self.app_container, connector_key):
            getattr(self.app_container, connector_key).override(providers.Object(connector))
        else:
            cache = getattr(self.app_container, "connectors_map", None)
            if not isinstance(cache, OrderedDict):
                cache = OrderedDict(cache or {})
                self.app_container.connectors_map = cache

            cache.pop(connector_id, None)
            cache[connector_id] = connector
            self._evict_stale_connectors(cache, keep=connector_id)

        if previous is None or previous is connector:
            return

        if _running_here(connector_id) or _reindexing_here(connector_id):
            # cleanup() nulls the connector's client and data source, and disposal
            # closes the processor a reindex publishes through, so closing one
            # mid-sync or mid-reindex kills that task. Leaking the pool is the
            # lesser evil, and is what this did before it started cleaning up at all.
            self.logger.warning(
                f"Replaced the live {connector_id} connector instance while a sync or "
                "reindex is using it; leaving the previous instance open so it can finish"
            )
            return

        self.logger.warning(f"Replaced the live {connector_id} connector instance; cleaning up the previous one")
        try:
            await dispose_connector(previous)
        except Exception as e:
            self.logger.warning(f"Failed to clean up the replaced {connector_id} connector instance: {e}")

    def _evict_stale_connectors(self, cache: OrderedDict, keep: str | None = None) -> None:
        """Drop least-recently-used connectors that nothing is using."""
        limit = connector_cache_max()
        if limit <= 0 or len(cache) <= limit:
            return

        for cached_id in list(cache.keys()):
            if len(cache) <= limit:
                break
            # Evicting a connector a sync or a reindex is using would pull the
            # client out from under it, and the one just stored is about to be
            # used by the caller that stored it -- when every other entry was
            # busy, that was the one evicted.
            if cached_id == keep or _running_here(cached_id) or _reindexing_here(cached_id):
                continue
            self._release_connector(cached_id, cache.pop(cached_id))

    def _release_connector(self, connector_id: str, connector: BaseConnector) -> None:
        """Close an evicted connector rather than leaking its sessions instead."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop: nothing safe to do, and the process is going away

        async def _close() -> None:
            try:
                await dispose_connector(connector)
            except Exception as e:  # eviction must never fail a sync
                self.logger.warning(
                    "Cleanup failed for evicted connector %s: %s", connector_id, e
                )

        _spawn_dispose(connector, _close(), name=f"evict_connector_{connector_id}")
        self.logger.info(
            "Evicted cached connector %s (cache limit %d)",
            connector_id, connector_cache_max(),
        )

    async def _connector_for_org(self, connector_id: str, org_id: str) -> tuple[dict[str, Any] | None, bool | None]:
        """The connector an event names, as stored (None: no such connector), and whether it is the event's org's to run.
        The second is None when the store did not answer: the caller returns False and the event is delivered again. The
        error itself is not raised: the consumer drops an event whose error it takes for final."""
        try:
            doc = await self.graph_provider.get_document(
                document_key=connector_id,
                collection=CollectionNames.APPS.value,
                raise_on_error=True,
            )
            return doc, not doc or await runs_for_org(self.graph_provider, connector_id, doc, org_id)
        except Exception as e:
            error_class.log_failure(self.logger, "connector.event.read_failed", e, include_error_text=False, connector_id=connector_id)
            return None, None

    def _build_data_store(self, org_id: str | None = None) -> GraphDataStore:
        """Build a graph data store"""
        return GraphDataStore(self.logger, self.graph_provider)

    def _config_service_for(self, org_id: str | None) -> ConfigurationService:
        """Config service for an event's org"""
        return self.app_container.config_service()

    async def _ensure_connector(
        self, connector_name: str, connector_id: str, *, sync_trigger: str | None = None
    ) -> BaseConnector | None:
        """
        Get connector from memory, or auto-initialize it if missing.
        Handles the case where the init event was missed or the service restarted.
        Checks that the connector is active in the database before initializing.
        ``sync_trigger`` is set when a sync needs it, so an init failure is recorded as that sync failing.
        """
        # Cacheable only where the cache can be invalidated. This process pops
        # the entry when credentials or filters change (see router); a process
        # without that hook would keep running with the credentials captured at
        # init() long after they changed, and against a connector the database
        # may already have disabled.
        cacheable = not sync_executor_enabled()

        connector = self._get_connector(connector_id) if cacheable else None
        if connector:
            return connector

        async with connector_init_lock(connector_id):
            # Re-check under the lock: every concurrent caller missed the check
            # above, and each would otherwise build a duplicate instance with its
            # own HTTP client and its own rate limiter.
            connector = self._get_connector(connector_id) if cacheable else None
            if connector:
                return connector

            self.logger.warning(
                f"{connector_name} connector {connector_id} not in memory — attempting auto-initialization"
            )
            return await self._auto_initialize_connector(connector_name, connector_id, sync_trigger=sync_trigger)

    async def get_or_init_connector(self, connector_name: str, connector_id: str) -> BaseConnector | None:
        """Live connector instance for HTTP callers, built from its app doc if missing."""
        return await self._ensure_connector(connector_name, connector_id)

    def _stored_connector_name(
        self, connector_doc: dict[str, Any], event_name: str, connector_id: str
    ) -> str:
        """The registry name of the instance's stored type, which picks its class.

        The event name is not trusted for this: the resync route takes it from the
        request body, so it could build one connector's class over another
        instance's config and credentials.
        """
        stored = _stored_type(connector_doc)
        if not stored:
            return event_name
        if stored != event_name:
            self.logger.warning(
                f"Event for connector {connector_id} names '{event_name}' but the "
                f"instance is '{stored}'; using '{stored}'"
            )
        return stored

    async def _auto_initialize_connector(
        self, connector_name: str, connector_id: str, *, sync_trigger: str | None = None
    ) -> BaseConnector | None:
        """Build and store a connector. Caller must hold ``connector_init_lock``.

        None when the app doc is missing or inactive, or the factory builds nothing; a failure to build raises.
        """
        cacheable = not sync_executor_enabled()
        connector_doc = await self.graph_provider.get_document(
            document_key=connector_id,
            collection=CollectionNames.APPS.value,
        )
        if not connector_doc:
            self.logger.error(
                f"Connector {connector_id} not found in database — skipping initialization"
            )
            return None
        if not connector_doc.get("isActive", False):
            self.logger.warning(
                f"Connector {connector_id} is not active in database — skipping initialization"
            )
            return None

        # Extract scope, createdBy and org from connector document
        scope = connector_doc.get("scope", "personal")
        created_by = connector_doc.get("createdBy", "")
        last_synced_by = connector_doc.get("lastSyncedBy", "") or None
        org_id = org_of(connector_doc) or await run_org_from_app_edge(self.graph_provider, connector_id)
        if not org_id or org_id == NOBODYS_ORG:
            # Without one the factory takes the first org.
            raise ValueError(f"Connector {connector_id} is no organization's: org_id must not be empty")
        config_service = self._config_service_for(org_id)
        data_store_provider = self._build_data_store(org_id)

        connector = await ConnectorFactory.initialize_connector(
            name=self._stored_connector_name(connector_doc, connector_name, connector_id),
            logger=self.logger,
            data_store_provider=data_store_provider,
            config_service=config_service,
            connector_id=connector_id,
            scope=scope,
            created_by=created_by,
            org_id=org_id,
            data_entities_processor_cls=get_data_entities_processor_cls(),
            notification_service=self.app_container.connector_notification_service(),
            connector_instance_name=connector_doc.get("name"),
            last_synced_by=last_synced_by,
            sync_trigger=sync_trigger,
        )

        if not connector:
            self.logger.error(
                f"Auto-initialization failed for {connector_name} connector {connector_id}"
            )
            return None

        if cacheable:
            await self._store_connector(connector_id, connector)
        self.logger.info(
            f"Auto-initialized {connector_name} connector {connector_id} successfully"
        )
        return connector

    async def process_event(self, event_type: str, payload: dict[str, Any]) -> bool:
        """Handle connector-specific events - implementing abstract method"""
        parts = event_type.split(".")
        # Exactly "<connector>.<action>": the action picks the handler, so a
        # connector name carrying its own dot must not be able to choose it.
        if len(parts) != 2:
            raise NonRetryableError(f"invalid sync event type (expected '<connector>.<action>'): {event_type}")
        connector_name = parts[0].replace(" ", "").lower()
        action = parts[1].lower()

        # Every line of the event, and of the tasks it starts, names the instance.
        # The event's name is only a fallback: the start path re-binds the stored type.
        with log_fields(connector_id=payload.get("connectorId"), connector_type=connector_name):
            self.logger.info(f"Handling {connector_name} connector event: {action}")

            bound = peek()
            here = (str(bound.org_id), str(payload.get("connectorId"))) if bound is not None else None
            if action != "delete" and here is not None and here not in _restored_here and delete_runs_here(*here):
                # The delete no longer holds the queue, so an event sent before it can come while it runs.
                self.logger.info(f"Dropping the {action} event of a connector that is being deleted")
                return True
            if action == "init":
                return await self._handle_init(connector_name, payload)
            elif action == "start":
                return await self._handle_start_sync(connector_name, payload)
            elif action == "resync":
                return await self._handle_start_sync(connector_name, payload)
            elif action == "reindex":
                return await self._handle_reindex(connector_name, payload)
            elif action == "delete":
                return await self._handle_delete(connector_name, payload)
            raise NonRetryableError(f"unknown {connector_name} connector event action: {action}")

    async def _handle_init(self, connector_name: str, payload: dict[str, Any]) -> bool:
        """Initializes the event service connector and its dependencies."""
        connector_id = payload.get("connectorId")
        if not connector_id:
            self.logger.error(
                f"'connectorId' is required in the payload for '{connector_name}.init' event."
            )
            return False

        # Shares the lock with the lazy-init paths so an init event and a
        # concurrent stream request cannot each build their own instance.
        async with connector_init_lock(connector_id):
            return await self._build_init_connector(connector_name, payload)

    async def _build_init_connector(self, connector_name: str, payload: dict[str, Any]) -> bool:
        """Build and store the connector. Caller must hold ``connector_init_lock``."""
        connector: BaseConnector | None = None
        try:
            org_id = payload.get("orgId")
            connector_id = payload.get("connectorId")
            if not org_id:
                self.logger.error(f"'orgId' is required in the payload for '{connector_name}.init' event.")
                return False

            self.logger.info(f"Initializing {connector_name} init sync service for org_id: {org_id} and connector_id: {connector_id}")
            config_service = self._config_service_for(org_id)
            # Built through the edition seam: the store may be org-scoped.
            data_store_provider = self._build_data_store(org_id)


            # Fetch scope and createdBy from database App node
            connector_doc, is_the_orgs = await self._connector_for_org(connector_id, org_id)
            if is_the_orgs is None:
                return False
            if not connector_doc:
                self.logger.error(f"Connector {connector_id} not found in database")
                return False
            if not is_the_orgs:
                self.logger.warning(f"Not initializing {connector_name} connector {connector_id}: it is not this organization's")
                return True
            scope = connector_doc.get("scope", "personal")
            created_by = connector_doc.get("createdBy", "")
            last_synced_by = connector_doc.get("lastSyncedBy", "") or None
            connector_instance_name = connector_doc.get("name")

            # Use generic connector factory
            connector = await ConnectorFactory.create_connector(
                name=self._stored_connector_name(connector_doc, connector_name, connector_id),
                logger=self.logger,
                data_store_provider=data_store_provider,
                config_service=config_service,
                connector_id=connector_id,
                scope=scope,
                created_by=created_by,
                org_id=org_id,
                data_entities_processor_cls=get_data_entities_processor_cls(),
                notification_service=self.app_container.connector_notification_service(),
                connector_instance_name=connector_instance_name,
                last_synced_by=last_synced_by,
            )

            if not connector:
                self.logger.error(f"Failed to create {connector_name} connector")
                return False

            is_initialized = await init_connector(connector)

            if not is_initialized:
                # The connector logged why; a refused setup is the customer's to fix.
                self.logger.warning(f"Failed to initialize {connector_name} connector (init returned False). Not storing in container.")
                await self._dispose_unstored(connector_name, connector)
                return False

            self.logger.info(f"Successfully initialized {connector_name} connector")

            await self._store_connector(connector_id, connector)

            return True
        except Exception:
            # A redelivered init builds another, and the factory handed this one an open processor.
            if connector is not None and not self._is_cached(connector_id, connector):
                await self._dispose_unstored(connector_name, connector)
            raise

    def _is_cached(self, connector_id: str, connector: BaseConnector) -> bool:
        """Whether the cache holds this instance. When the cache cannot be read,
        assume it does: closing a live connector breaks every task using it."""
        try:
            return self._get_connector(connector_id) is connector
        except Exception:
            return True

    async def _dispose_unstored(self, connector_name: str, connector: BaseConnector) -> None:
        """Close a connector that failed init() and is never stored. The factory
        handed it an open processor, and a redelivered init event builds another."""
        try:
            await dispose_connector(connector)
        except Exception as e:
            self.logger.warning(f"Failed to clean up {connector_name} after a failed init: {e}")

    async def _handle_start_sync(self, connector_name: str, payload: dict[str, Any]) -> bool:
        """Queue immediate start of the sync service"""
        org_id = payload.get("orgId")
        connector_id = payload.get("connectorId")
        full_sync = payload.get("fullSync", False)

        if not org_id:
            self.logger.error("orgId is required in start sync payload")
            return False

        coordinator = get_coordinator()
        if coordinator is None:
            self.logger.error(
                "No sync lease manager configured — refusing to start %s sync for "
                "%s rather than risk two workers syncing it at once",
                connector_name, connector_id,
            )
            return False

        # A MANUAL connector's boot resume (bootResume) is owed only while the
        # interrupted full sync still is. Checked before admission: a stop that
        # landed while this event waited for the consumers cleared
        # pendingResync, and queueing it at capacity (_mark_queued) or recording
        # it behind a running sync (_persist_pending_resync) would write the
        # flag straight back and undo the stop. A failed read redelivers.
        boot_resume = bool(payload.get("bootResume"))
        if boot_resume:
            owed = await self._boot_resume_still_owed(connector_id)
            if owed is None:
                return False
            if not owed:
                self.logger.info(
                    f"Not resuming {connector_id}: its interrupted full sync is no "
                    "longer owed (stopped, disabled or already run since boot)"
                )
                return True

        # Before anything is written or admitted: another org's connector keeps its queue entry, its pending request and its lease.
        connector_doc, is_the_orgs = await self._connector_for_org(connector_id, org_id)
        if is_the_orgs is None:
            return False
        if not is_the_orgs:
            return await self._refuse_sync(connector_name, connector_id, connector_doc)

        # R6: keep one org's syncs together where a build can. Checked before
        # the connector claim so a handed-back event costs nothing but a
        # republish.
        if await self._org_affinity_bounced(connector_name, payload, org_id):
            return True

        # Admission is the first side effect. Everything below it is either slow
        # (_ensure_connector does OAuth and HTTP) or destructive (the full-sync
        # prep deletes sync points), and both were previously unguarded — two
        # workers could wipe the same connector's sync points.
        #
        # Capacity is decided inside begin(), not after it, so there is no window
        # in which we hold the lease purely to find out we cannot use it. That
        # window is what forced a release-then-write and let another writer's
        # SYNCING be overwritten by our late QUEUED.
        try:
            admission, lease = await coordinator.begin(
                connector_id,
                org_id=org_id,
                message_ts_ms=_message_timestamp_ms(payload),
            )
        except Exception as e:
            # Fail closed. Returning False redelivers the event, which is the
            # right outcome: better a retried sync than two concurrent ones.
            self.logger.error(
                f"Could not admit sync for {connector_id}: {e}", exc_info=True
            )
            return False

        # A boot resume's event carries the licence its claim holds. It is redeemed in the claim store, once, before anything
        # starts: a licence that was taken over (its holder stalled, a peer adopted the resume) is gone, and the event is
        # dropped. A store that cannot answer redelivers the event: nothing starts on a licence nobody can check.
        licence = payload.get("resumeLicence")
        if licence:
            verdict = await redeem_licence(str(connector_id), str(licence))
            if verdict is not True:
                if lease is not None:
                    await coordinator.end(lease)
                    self._schedule_drain()
                if verdict is None:
                    self.logger.warning(f"Could not check the resume licence of {connector_id}; redelivering the event")
                    return False
                self.logger.info(f"Resume of {connector_id} dropped: its licence was taken over or already used")
                return True

        # Every branch below acks. A False result makes the consumer treat the
        # event as a transient failure and redeliver it, stalling the partition
        # behind a connector that is working fine.
        if admission is Admission.AT_CAPACITY:
            return await self._mark_queued(
                connector_id, full_sync=bool(full_sync), boot_resume=boot_resume
            )

        if admission is Admission.HELD_ELSEWHERE:
            # A request made before the running sync was admitted is served by
            # it. Recording it anyway turned every duplicate of an event already
            # consumed -- two drains publishing the same queued connector, a
            # re-publish of a request that was merely slow to arrive -- into a
            # second, back-to-back sync.
            held_since_ms = getattr(coordinator, "held_since_ms", None)
            held_since = held_since_ms(connector_id) if callable(held_since_ms) else None
            requested_at = _message_timestamp_ms(payload)
            if (
                not full_sync
                and isinstance(held_since, int)
                and requested_at is not None
                and requested_at <= held_since
            ):
                self.logger.info(
                    f"Resync for {connector_id} predates the sync already running; "
                    "that sync serves it"
                )
                return True
            # Made before the user stopped the running sync, but consumed after
            # /sync/stop cleared the flags: recording it now would restart what
            # they just stopped. A request with no timestamp (re-enable) is kept.
            stopped_at_ms = getattr(coordinator, "stopped_at_ms", None)
            stopped_at = stopped_at_ms(connector_id) if callable(stopped_at_ms) else None
            if (
                isinstance(stopped_at, int)
                and requested_at is not None
                and requested_at <= stopped_at
            ):
                self.logger.info(
                    f"Resync for {connector_id} was made before the running sync was "
                    "stopped; dropping it"
                )
                return True
            # The request is carried only by this event, so persist the intent
            # rather than dropping it. Without this a resync asked for while one
            # is running is acked and forgotten, with nothing to tell the caller
            # — and if the running sync started before the connector was fully
            # configured, the connector never syncs at all. The owning sync
            # re-triggers this on completion.
            await self._persist_pending_resync(connector_id, full_sync=bool(full_sync))
            return True

        if admission is not Admission.GRANTED or lease is None:
            # REFUSED_BY_STOP: the user asked to stop this very request while it
            # was in flight. Recording intent here would undo their stop.
            log_event(self.logger, "sync_run.refused", reason=admission.value)
            return True

        try:
            result, _ = await self._start_sync_with_lease(
                connector_name, payload, lease, coordinator
            )
            return result
        finally:
            # Only the spawned task releases the lease, via run_sync_task's
            # shielded finalizer. Every path that does *not* spawn one has to
            # release here, or the connector stays un-startable for a full TTL.
            #
            # The lease itself is the record of whether one was spawned:
            # `spawn()` assigns lease.task before anything downstream can raise.
            # A bool returned through the call could not survive the full-sync
            # handler (which returned a hardcoded False) or a CancelledError
            # (which never reaches `except Exception`), and releasing a lease a
            # live task owns lets another process acquire it and run a second sync.
            if lease.task is None:
                await coordinator.end(lease)
                # A slot came free without a sync ending, so no finalizer will
                # drain: with a limit of 1 or 2, a connector parked behind this
                # admission would otherwise wait for an unrelated sync to finish.
                self._schedule_drain()

    async def _refuse_sync(self, connector_name: str, connector_id: str, connector_doc: dict[str, Any]) -> bool:
        """Refuse a sync asked for by an org the connector is not certain to belong to. Returns whether to ack the event.

        Another org's queue entry is left as it is: that org's own sync is owed. One that is nobody's is dropped, since no org
        may run it and every drain would publish it again."""
        self.logger.warning(f"Skipping {connector_name} sync for {connector_id}: it is not this organization's")
        try:
            owner = org_of(connector_doc) or await run_org_from_app_edge(self.graph_provider, connector_id)
        except Exception as e:
            error_class.log_failure(self.logger, "connector.event.read_failed", e, include_error_text=False, connector_id=connector_id)
            return False
        if not owner or owner == NOBODYS_ORG:
            await self._drop_queued_intent(connector_id, connector_doc)
        return True

    def _schedule_drain(self) -> None:
        async def _drain() -> None:
            try:
                await drain_queued_syncs(self.graph_provider, self.logger)
            except Exception as e:
                self.logger.error(f"Could not release queued syncs: {e}")

        try:
            task = asyncio.get_running_loop().create_task(_drain(), name="drain_after_release")
        except RuntimeError:
            return
        _evict_tasks.add(task)
        task.add_done_callback(_evict_tasks.discard)

    async def _start_sync_with_lease(
        self,
        connector_name: str,
        payload: dict[str, Any],
        lease: SyncLease,
        coordinator: SyncCoordinator,
    ) -> tuple[bool, bool]:
        """Returns (ack the event?, was the lease handed to a sync task?)."""
        org_id = payload.get("orgId")
        connector_id = payload.get("connectorId")
        full_sync = payload.get("fullSync", False)
        handed_off = False
        cacheable = not sync_executor_enabled()

        connector_doc, is_the_orgs = await self._connector_for_org(connector_id, org_id)
        if is_the_orgs is None:
            return False, False
        # The stored type, not the event's (the resync route takes that from the request body).
        # Scoped here: a caller outside process_event must not keep it on its task (the consumer loop).
        with log_fields(connector_type=_stored_type(connector_doc) or None):
            # A push source has nothing to sync, whoever asks: a resync button, a schedule, a resume. Ahead of the
            # full-sync prep. The event's name only for a read that answered nothing.
            if (_stored_type(connector_doc) or connector_name) == _PUSH_CONNECTOR_NAME:
                self.logger.info(f"Skipping sync for {connector_id}: content is pushed into it, not synced")
                await self._drop_queued_intent(connector_id, connector_doc)
                return True, False

            # Ahead of _ensure_connector, which does OAuth and HTTP: no point paying
            # for an init on a connector the database has already disabled.
            if connector_doc and (
                connector_doc.get(ConnectorStateKeys.IS_ACTIVE) is False
                or connector_doc.get(ConnectorStateKeys.IS_AUTHENTICATED) is False
                or connector_doc.get("status") == "DELETING"
            ):
                self.logger.warning(
                    f"Skipping {connector_name} sync for {connector_id}: connector is "
                    "disabled, being deleted, or requires re-authentication"
                )
                # A queue entry for it is owed nothing now; left QUEUED, every drain
                # would publish it again.
                await self._drop_queued_intent(connector_id, connector_doc)
                # Acked, not retried: this is a deliberate state, so redelivering
                # would stall the partition behind a connector that will never run.
                # Re-enabling publishes a fresh event.
                return True, False
            # Not run with the credentials of a connector that is another org's, or nobody's.
            if not is_the_orgs:
                return await self._refuse_sync(connector_name, connector_id, connector_doc), False

            trigger = payload.get("trigger")
            connector = await self._ensure_connector(
                connector_name, connector_id, sync_trigger=SyncTrigger.parse(trigger).value
            )
            if not connector:
                self.logger.error(f"{connector_name.capitalize()} {connector_id} connector could not be initialized")
                return False, False

            synced_by = payload.get("syncedBy", "")
            # A schedule carries the id of whoever set it up; only a click is "started by" someone.
            started_by = synced_by if trigger == "manual" and synced_by else None
            if synced_by:
                await self.graph_provider.update_node(
                    connector_id, CollectionNames.APPS.value,
                    {"lastSyncedBy": synced_by},
                )
                connector.last_synced_by = synced_by

            pending_full_sync = False
            if connector_doc:
                pending_full_sync = bool(connector_doc.get(ConnectorStateKeys.PENDING_FULL_SYNC, False))

            # Merge payload fullSync with pending flag - if either is true, do full sync
            effective_full_sync = bool(full_sync) or pending_full_sync

            if pending_full_sync:
                self.logger.info(f"Connector {connector_id} has pendingFullSync flag set, will perform full sync")

            self.logger.info(f"Starting {connector_name} sync service for org_id: {org_id}, full_sync: {effective_full_sync} (payload: {full_sync}, pending: {pending_full_sync})")

            if lease.stop_requested.is_set():
                # Stopped while _ensure_connector ran. The full-sync prep below is
                # destructive (sync points), and the caller was already
                # told the sync stopped. A start that came from the drain left the
                # row QUEUED; /sync/stop saw the lease and did not repair it, so the
                # drain's stale arm would start it again two minutes later.
                self.logger.info(f"Sync for {connector_id} stopped before it started")
                # Re-read: connector_doc predates _ensure_connector, and a delete in
                # that window both stops this lease and writes DELETING, which the
                # stale QUEUED would overwrite with IDLE.
                await self._drop_queued_intent(connector_id)
                return True, False

            if payload.get("bootResume"):
                # Checked again before admission too, but _ensure_connector above
                # does OAuth and HTTP and can take seconds. A /sync/stop in that
                # window finds no running task to stop and only clears
                # pendingResync, and the prep below would delete the sync points of
                # a sync the person stopped. Events nobody marked (the Sync button,
                # the drain, schedules) never get here.
                owed = await self._boot_resume_still_owed(connector_id)
                if owed is None:
                    return False, False
                if not owed:
                    self.logger.info(
                        f"Not resuming {connector_id}: its interrupted full sync is no "
                        "longer owed (stopped, disabled or already run since boot)"
                    )
                    return True, False
                # Owed means this fresh read found pendingFullSync. The event itself
                # carries fullSync false, and connector_doc above was read before
                # _ensure_connector: if the flag was set since, the resume would run
                # incrementally first and leave it set for the next sync.
                pending_full_sync = True
                effective_full_sync = True

            licence = payload.get("resumeLicence") or payload.get("rowFence")
            fenced_token: str | None = None
            if licence:
                # The licence's first side effect, before the full-sync prep and before the spawn: a compare-and-set on the
                # row keyed by the token. A redelivery after a completed start, or a zombie consumer racing its successor, finds
                # the token already there and is dropped; no clock takes part.
                began = await begin_licence(
                    self.graph_provider, connector_id, str(licence),
                    AppStatus.FULL_SYNCING.value if effective_full_sync else AppStatus.SYNCING.value,
                    over_run=_over_run(payload),
                )
                if began is None:
                    self.logger.warning(f"Could not record the start of {connector_id}'s resume licence; redelivering the event")
                    return False, False
                if began == LIVE_RUN:
                    # Another process's run is alive on the row (this process's own lease cannot see it). Nothing is begun; the catch-up
                    # is on the row and that run's finish hands it back.
                    self.logger.info(f"Resume of {connector_id} not begun: a run is alive; its finish will run the connector once more")
                    return True, False
                if not began:
                    self.logger.info(f"Resume of {connector_id} dropped: a delivery of this event already began it")
                    return True, False
                fenced_token = str(licence)
                await mark_if_stopped(self.graph_provider, self.logger, connector_id, lease)

            if effective_full_sync:
                # No "is one already running" check here: begin() above already
                # settled admission, and it is this call that holds the claim. Asking
                # again declined every full sync against its own lease -- a newly
                # created connector never synced at all.
                # --- Full sync: acquire lock for the prep phase ---
                try:
                    await self._update_app_status(
                        connector_id,
                        status=AppStatus.FULL_SYNCING.value,
                        is_locked=True,
                    )
                    await mark_if_stopped(self.graph_provider, self.logger, connector_id, lease)
                    self.logger.info(f"Set status=FULL_SYNCING, isLocked=True for connector {connector_id}")
                except Exception as lock_err:
                    self.logger.error(f"Failed to set lock for connector {connector_id}: {lock_err}")
                    if fenced_token:
                        await release_licence(self.graph_provider, connector_id, fenced_token)  # the redelivery retries the start
                    return False, False

                # The prep below deletes sync edges before the sync task runs: the knowledge hub stops listing this
                # connector from its precomputed scopes first.
                prep_generation = await self._kh_scope_begin(connector_id)

                try:
                    # Delete sync points
                    self.logger.info(f"Full sync requested - deleting sync points for connector {connector_id}")
                    sync_points_reset = False
                    try:
                        deleted_count, success = await self.graph_provider.delete_sync_points_by_connector_id(
                            connector_id=connector_id
                        )
                        if success:
                            self.logger.info(f"Successfully deleted {deleted_count} sync points for connector {connector_id}")
                            sync_points_reset = True
                        else:
                            self.logger.warning(f"Failed to delete sync points for connector {connector_id}, continuing with sync")
                    except Exception as sync_point_error:
                        self.logger.error(f"Error deleting sync points for connector {connector_id}: {sync_point_error}")
                        self.logger.warning("Continuing with sync despite sync point deletion failure")

                    # The connector's links are not deleted here. Deleting them up front
                    # left everything a sync cut off partway had not reached yet
                    # readable by nobody, and emptied the connector's stats until the
                    # sync re-linked it. The sync replaces each node's links as it
                    # re-reads it, and once it has run to the end removes the links of
                    # the nodes it did not see (run_sync_task).

                    # Schedule the background sync task. Holding the lease means
                    # no other task in this process can be running this connector,
                    # so start_if_idle declining here is a bug state, not a race —
                    # it is logged loudly rather than treated as normal.
                    task = await coordinator.spawn(
                        lease,
                        run_sync_task(
                            connector,
                            connector_id,
                            self.graph_provider,
                            self.logger,
                            start_status=AppStatus.FULL_SYNCING.value,
                            lease=lease,
                            coordinator=coordinator,
                            close_connector=not cacheable,
                            resync_spec=SyncSpec(
                                connector_id=connector_id,
                                connector_name=connector_name,
                                org_id=org_id,
                            ),
                            trigger=trigger,
                            started_by=started_by,
                            sync_points_reset=sync_points_reset,
                        ),
                    )

                    if task is None:
                        # A sync is already running for this connector in this
                        # process. Declining beats cancelling and restarting it —
                        # that discards work already done, and a sync slower than its
                        # own trigger interval would restart for ever and never
                        # finish. Record the intent so it is re-issued rather than
                        # silently dropped; the running sync hands it back from its
                        # finalizer.
                        self.logger.info(
                            f"Full sync for {connector_id} declined: one is already running. "
                            f"Recorded pendingResync for re-issue when it finishes."
                        )
                        await self._persist_pending_resync(connector_id, full_sync=True)
                        # The running sync ends only its own mark, not this one.
                        await self._kh_scope_end(connector_id, prep_generation, stamp=False)
                    else:
                        handed_off = True
                        # The task's first status write clears pendingFullSync. Clearing
                        # it here as well wrote the app doc at the same moment, and
                        # ArangoDB failed one of the two writes.
                        self.logger.info(f"Started full sync task for {connector_name} {connector_id}")

                except Exception as e:
                    self.logger.error(f"Failed during full sync prep for {connector_id}: {e}")
                    if fenced_token:
                        await release_licence(self.graph_provider, connector_id, fenced_token)  # the redelivery retries the start
                    # No sync task will end this mark; the next stamp picks up whatever the prep deleted.
                    await self._kh_scope_end(connector_id, prep_generation, stamp=False)
                    # Release lock immediately so the connector is not stuck
                    try:
                        await self._update_app_status(connector_id, status=AppStatus.IDLE.value, is_locked=False)
                    except Exception as revert_err:
                        self.logger.error(f"Failed to revert lock for connector {connector_id}: {revert_err}")
                    return False, False

                # Prep done and task scheduled — release the lock now.
                # Status stays FULL_SYNCING until run_sync() finishes.
                try:
                    if await self._release_full_sync_lock(connector_id):
                        self.logger.info(f"Released lock for connector {connector_id} (status remains FULL_SYNCING)")
                except Exception as unlock_err:
                    self.logger.error(f"Failed to release lock for connector {connector_id}: {unlock_err}")
                    # Non-fatal: sync task is already running; log and continue

            else:
                # --- Normal sync: run_sync_task writes SYNCING as its first act ---
                try:
                    task = await coordinator.spawn(
                        lease,
                        run_sync_task(
                            connector,
                            connector_id,
                            self.graph_provider,
                            self.logger,
                            lease=lease,
                            coordinator=coordinator,
                            close_connector=not cacheable,
                            resync_spec=SyncSpec(
                                connector_id=connector_id,
                                connector_name=connector_name,
                                org_id=org_id,
                            ),
                            trigger=trigger,
                            started_by=started_by,
                        ),
                    )
                except BaseException:
                    if fenced_token:
                        # the redelivery of this event retries the start (it redeems the same licence)
                        await asyncio.shield(release_licence(self.graph_provider, connector_id, fenced_token))
                    raise
                if task is None:
                    # Same reasoning as the full-sync path above: decline, record,
                    # re-issue on completion.
                    self.logger.info(
                        f"Sync for {connector_id} declined: one is already running. "
                        f"Recorded pendingResync for re-issue when it finishes."
                    )
                    await self._persist_pending_resync(connector_id)
                else:
                    handed_off = True
                    self.logger.info(f"Started sync task for {connector_name} {connector_id}")

            return True, handed_off

    async def _org_affinity_bounced(
        self, connector_name: str, payload: dict[str, Any], org_id: str | None
    ) -> bool:
        """Whether this event was handed back for another process to run.

        One process here, so there is nowhere to hand it to.
        """
        return False

    async def _await_sync_stop(self, connector_id: str, *, waited_here: bool) -> bool:
        """Ask the connector's sync, on whichever process, to stop, and wait briefly for it. ``waited_here``: the caller has
        already waited for the work in this process, so a sync that runs here gets no second wait.

        The owner notices within one heartbeat interval, so the wait only needs
        to cover that plus a little slack. Returns whether the connector was
        actually free by the end.
        """
        coordinator = get_coordinator()
        if coordinator is None:
            return True

        try:
            if not await coordinator.request_stop(connector_id):
                return True
        except Exception as e:
            self.logger.error(f"Could not request stop for {connector_id}: {e}")
            return True

        if waited_here and coordinator.is_running_here(connector_id):
            return False

        wait_sec = stop_wait_sec(self.logger)
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            try:
                if not await coordinator.is_running(connector_id):
                    return True
            except Exception:
                return True

        self.logger.warning(
            "Connector %s was still syncing %s after %ss; continuing anyway",
            connector_id, "in this process" if coordinator.is_running_here(connector_id) else "on another process", wait_sec,
        )
        return False

    async def _boot_resume_still_owed(self, connector_id: str) -> bool | None:
        """Whether a bootResume event is still owed, read fresh.

        None when the read failed. That is neither answer: dropping the event
        would lose a resume that is owed (nothing publishes it again until the
        next boot), and running it could start a sync someone stopped. Callers
        return False for it, which redelivers the event. raise_on_error: by
        default a failed read answers None, which would read as "no such
        connector" and drop the resume.
        """
        try:
            doc = await self.graph_provider.get_document(
                document_key=connector_id,
                collection=CollectionNames.APPS.value,
                raise_on_error=True,
            )
        except Exception as e:
            self.logger.warning(
                f"Could not re-read {connector_id} before resuming it; "
                f"redelivering the event: {e}"
            )
            return None
        return resumes_interrupted_full_sync(doc if isinstance(doc, dict) else None)

    async def _mark_queued(
        self, connector_id: str, *, full_sync: bool = False, boot_resume: bool = False
    ) -> bool:
        """Accepted but not started: at the concurrency limit.

        Status is what the UI reads, and pendingResync is what actually gets the
        sync run later — the drain in the finalizer re-issues it when a slot
        frees. Without the status the connector would sit showing IDLE with a
        sync pending, which reads as the request having been dropped.

        Returns whether to ack the event. False when the request could not be
        recorded (the row could not be read, or a write failed): acking it would
        drop the request, so it is redelivered, as for any failed write.
        """
        # queue_behind_run reads the row and writes only what the row allows: a live run is told of the request and left running (a
        # blind QUEUED made its heartbeat fail and stopped it), a disabled, signed-out or deleting connector is not parked (no start
        # would ever run it, and every drain would publish it again), and a boot resume whose interrupted full sync is no longer owed
        # is dropped (a stop may have landed since it was published).
        result = await queue_behind_run(
            self.graph_provider, connector_id, full_sync=full_sync, boot_resume=boot_resume, logger=self.logger,
        )
        if result is QueueResult.QUEUED:
            self.logger.info(
                "Queued %s (fullSync=%s): at the sync concurrency limit of %d",
                connector_id, full_sync, _safe_limit(self.logger),
            )
        elif result is QueueResult.DELETING:
            self.logger.info(f"Not queueing {connector_id}: it is disabled, deleting or signed out")
            await self._drop_queued_intent(connector_id)
        elif result is QueueResult.NOT_OWED:
            self.logger.info(f"Not queueing {connector_id}: its interrupted full sync is no longer owed")
        elif result is QueueResult.UNKNOWN:
            self.logger.error(f"Failed to mark {connector_id} queued: its row could not be read or never held still")
            return False
        return True

    async def _drop_queued_intent(
        self, connector_id: str, doc: dict[str, Any] | None = None
    ) -> None:
        """Clear a queue entry or a pending request that must no longer run.

        Without `doc` the current one is read; pass one only when it was read
        just before, with nothing awaited in between.
        """
        if doc is None:
            try:
                doc = await self.graph_provider.get_document(
                    connector_id, CollectionNames.APPS.value
                )
            except Exception as e:
                self.logger.error(f"Could not read {connector_id} to clear its queue entry: {e}")
                return
        if not isinstance(doc, dict):
            return
        queued = doc.get("status") == AppStatus.QUEUED.value
        if not queued and not doc.get(ConnectorStateKeys.PENDING_RESYNC):
            return
        updates: dict[str, Any] = {
            ConnectorStateKeys.PENDING_RESYNC: False,
            "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
        }
        if queued:
            updates["status"] = AppStatus.IDLE.value
        try:
            await self.graph_provider.update_node(
                connector_id, CollectionNames.APPS.value, updates
            )
        except Exception as e:
            self.logger.error(f"Could not clear the queued intent of {connector_id}: {e}")

    async def _persist_pending_resync(
        self, connector_id: str, *, full_sync: bool = False
    ) -> None:
        """Remember a resync we had to decline, so it is re-issued later."""
        updates: dict[str, Any] = {ConnectorStateKeys.PENDING_RESYNC: True}
        if full_sync:
            updates[ConnectorStateKeys.PENDING_FULL_SYNC] = True
        try:
            await self.graph_provider.update_node(
                connector_id, CollectionNames.APPS.value, updates
            )
            self.logger.info(
                "Recorded pending resync for %s (fullSync=%s) — it was declined "
                "because a sync is already running", connector_id, full_sync,
            )
        except Exception as e:
            self.logger.error(
                f"Failed to persist pending resync for {connector_id}: {e}"
            )

    async def _kh_scope_begin(self, connector_id: str) -> int | None:
        """Mark the connector's knowledge hub scopes stale before a write; the generation this writer owns."""
        try:
            return await self.graph_provider.kh_scope_mark_stale(connector_id)
        except Exception as e:
            self.logger.error(f"Could not mark knowledge hub scopes stale for {connector_id}: {e}")
            return None

    async def _kh_scope_end(self, connector_id: str, generation: int | None, *, stamp: bool) -> None:
        """End this writer's mark and, when the scope listing is enabled, re-stamp from what it left."""
        if generation is None:
            return
        try:
            await self.graph_provider.kh_scope_sync_ended(connector_id, generation)
            if stamp and await self.graph_provider.kh_scope_enabled():
                await self.graph_provider.kh_scope_stamp(connector_id)
        except Exception as e:
            self.logger.error(f"Knowledge hub scope stamp failed for {connector_id}: {e}")

    @staticmethod
    def _reindex_task_key(
        connector_id: str,
        record_id: str | None,
        record_group_id: str | None,
        depth: int,
        user_key: str | None,
        status_filters: list[str] | None,
        stages: list[str] | None = None,
    ) -> str:
        """Identify a reindex request by everything that changes its result set.

        A redelivered event must collapse onto the running task, but two genuinely
        different requests (reindex-FAILED then reindex-AUTO_INDEX_OFF, or the same
        folder at a different depth) must be allowed to run side by side.
        """
        target = record_id or record_group_id or "*"
        filters = ",".join(sorted(status_filters or []))
        key = f"reindex:{connector_id}:{target}:{depth}:{user_key or '*'}:{filters}"
        return f"{key}:stages={','.join(sorted(stages))}" if stages else key

    async def _handle_reindex(self, connector_name: str, payload: dict[str, Any]) -> bool:
        """Validate a reindex event and hand the work to a background task.

        Returns as soon as the task is scheduled. The reindex itself can run for
        hours, and this handler is awaited inline by the Kafka poll loop — doing the
        work here would stall polling past max.poll.interval.ms, get the consumer
        evicted, and have the event redelivered forever.

        Supports three modes:
        1. Record with depth: recordId + depth - reindex a folder and its children
        2. Record group with depth: recordGroupId + depth - reindex all records in a record group
        3. Status-based: statusFilters - reindex records by indexing status (e.g., FAILED)
        """
        connector_id = payload.get("connectorId")
        org_id = payload.get("orgId")
        record_id = payload.get("recordId")
        record_group_id = payload.get("recordGroupId")
        depth = payload.get("depth", 0)
        raw_status_filters = payload.get("statusFilters")
        user_key = payload.get("userKey")
        # Only a literal true: a user's Force reindex (never a string, never a default).
        force = payload.get("force") is True
        # Parent-scoped modes: optional filter; connector-wide mode: default FAILED,
        # except for KB connectors, where a KB-wide reindex means "reindex everything".
        status_filters: list[str] | None = None
        if record_id is not None or record_group_id is not None:
            status_filters = raw_status_filters if raw_status_filters else None
        elif connector_name == Connectors.KNOWLEDGE_BASE.value.lower():
            status_filters = raw_status_filters if raw_status_filters else None
        else:
            status_filters = raw_status_filters if raw_status_filters else ["FAILED"]

        raw_stages = payload.get("stages")
        stages: list[str] | None = None
        if raw_stages is not None:
            stages = (
                [s for s in cast("list[object]", raw_stages) if isinstance(s, str) and s in RETRYABLE_STAGES]
                if isinstance(raw_stages, list)
                else []
            )
            # Faults of the payload itself: a redelivery cannot fix them.
            if not stages:
                raise NonRetryableError(f"Reindex event names no stage that can be re-run: {raw_stages!r}")
            if record_id is not None or record_group_id is not None:
                raise NonRetryableError("Re-running pipeline stages is connector-wide only")
            if len({RETRYABLE_STAGES[s] for s in stages}) > 1:
                raise NonRetryableError(f"Stages re-run together must be selected the same way: {stages!r}")
            # Records are selected by the stages' own status, and a retry is for what failed.
            status_filters = raw_status_filters if raw_status_filters else [ProgressStatus.FAILED.value]

        if not org_id:
            raise NonRetryableError("reindex event has no orgId")

        if not connector_id:
            self.logger.error("connectorId is required in payload for reindex event")
            return False

        # Mode 4: the records the file-type re-queue moved out of FILE_TYPE_NOT_SUPPORTED.
        raw_ids = payload.get("recordIds")
        requeue_ids: list[str] | None = None
        if raw_ids is not None:
            if (
                not isinstance(raw_ids, list)
                or not 0 < len(raw_ids) <= MAX_REQUEUE_IDS
                or not all(isinstance(i, str) and i for i in raw_ids)
                or record_id is not None or record_group_id is not None or raw_stages is not None
            ):
                self.logger.error("Reindex event with recordIds must name 1 to %d record ids and nothing else to select by", MAX_REQUEUE_IDS)
                return False
            requeue_ids = list(dict.fromkeys(raw_ids))

        _, is_the_orgs = await self._connector_for_org(connector_id, org_id)
        if is_the_orgs is None:
            return False
        if not is_the_orgs:
            self.logger.warning(f"Skipping {connector_name} reindex for {connector_id}: it is not this organization's")
            return True

        connector = await self._ensure_connector(connector_name, connector_id)
        if not connector:
            self.logger.error(f"{connector_name.capitalize()} {connector_id} connector could not be initialized")
            return False

        # Reject a connector whose app name maps to no known Connectors member,
        # while we can still report it synchronously.
        enum_key = connector.app.get_app_name().name.upper().replace(" ", "_")
        if not getattr(Connectors, enum_key, None):
            self.logger.error(f"Unknown connector name: {connector_name}")
            return False

        if requeue_ids is not None:
            ids_key = hashlib.sha256("\n".join(sorted(requeue_ids)).encode()).hexdigest()[:32]
            task = await reindex_task_manager.start_if_idle(
                # Under the reindex prefix, so cache eviction and connector deletion see and stop it.
                f"reindex:{connector_id}:requeue:{ids_key}",
                self._requeue_records(connector, connector_id, org_id, requeue_ids),
            )
            if task is None:
                self.logger.info(f"Re-queue of these records already running for {connector_id}")
            return True

        task_key = self._reindex_task_key(
            connector_id, record_id, record_group_id, depth, user_key, status_filters, stages
        )
        task = await reindex_task_manager.start_if_idle(
            task_key,
            self._run_reindex(
                connector=connector,
                connector_name=connector_name,
                connector_id=connector_id,
                org_id=org_id,
                record_id=record_id,
                record_group_id=record_group_id,
                depth=depth,
                user_key=user_key,
                status_filters=status_filters,
                stages=stages,
                force=force,
            ),
        )
        if task is None:
            self.logger.info(
                f"Reindex already running for {connector_name} {connector_id} ({task_key}) - ignoring duplicate event"
            )
        return True

    async def _requeue_records(
        self, connector: BaseConnector, connector_id: str, org_id: str, record_ids: list[str]
    ) -> None:
        """Hand the connector the named records that are still where the re-queue left them.

        QUEUED for most connectors; AUTO_INDEX_OFF with no reason for one that parks them
        (``REQUEUE_PARKED``). A record that moved on since, or belongs elsewhere, is left alone.
        """
        parked = type(connector).REQUEUE_PARKED
        expected = ProgressStatus.AUTO_INDEX_OFF.value if parked else ProgressStatus.QUEUED.value
        typed = await self.graph_provider.get_typed_records_batch(record_ids, raise_on_error=True)
        records = [
            r for r in (typed.get(i) for i in record_ids)
            if r is not None
            and r.org_id == org_id and r.connector_id == connector_id
            and r.indexing_status == expected and not (parked and r.reason)
            and not r.is_placeholder and not r.is_deleted
        ]
        records = await _records_in_scope(self.graph_provider, connector, connector_id, records, self.logger)
        if records:
            await connector.requeue_records(records)
        self.logger.info(f"Re-queued {len(records)} of {len(record_ids)} record(s) for {connector_id}")

    async def _run_reindex(
        self,
        connector: BaseConnector,
        connector_name: str,
        connector_id: str,
        org_id: str,
        record_id: str | None,
        record_group_id: str | None,
        depth: int,
        user_key: str | None,
        status_filters: list[str] | None,
        stages: list[str] | None = None,
        *,
        force: bool = False,
    ) -> None:
        """Walk every matching record once and hand each batch to the connector.

        Pages with a keyset cursor rather than an offset. The result set mutates
        while we iterate — records leave it as we set them NOT_STARTED, and the
        indexing service can push them back into it by marking them FAILED — so a
        positional offset both skips records and never terminates. A cursor only
        moves forward, so every record is visited at most once and the walk is a
        single pass over the key range regardless of what changes underneath it.
        """
        scope_generation = await self._kh_scope_begin(connector_id)
        try:
            with forced_by_user(forced=force):
                await self._reindex_batches(
                    connector, connector_name, connector_id, org_id, record_id, record_group_id, depth,
                    user_key, status_filters, stages,
                )
        finally:
            await self._kh_scope_end(connector_id, scope_generation, stamp=True)

    async def _reindex_batches(
        self,
        connector: BaseConnector,
        connector_name: str,
        connector_id: str,
        org_id: str,
        record_id: str | None,
        record_group_id: str | None,
        depth: int,
        user_key: str | None,
        status_filters: list[str] | None,
        stages: list[str] | None = None,
    ) -> None:
        if record_id is not None:
            self.logger.info(f"Starting reindex for {connector_name}, {connector_id} connector record {record_id} with depth {depth}")
        elif record_group_id is not None:
            self.logger.info(f"Starting reindex for {connector_name}, {connector_id} connector record group {record_group_id} with depth {depth}")
        else:
            self.logger.info(f"Starting reindex for {connector_name}, {connector_id} connector with status filters: {status_filters}")

        batch_size = 100
        after_key: str | None = None
        fetches = 0
        total_processed = 0
        failed_batches = 0
        first_error: Exception | None = None

        # A record the indexing service is actively working on must not be
        # republished: that would run two pipelines against the same
        # virtualRecordId. Everything else, including AUTO_INDEX_OFF, is fair game.
        exclude_statuses = [ProgressStatus.IN_PROGRESS.value]
        # A Force reindex that stores its request on the record (``REFRESH_INTENT_WRITE``) also meets the records
        # that are running now: they are not published (that would start a second pipeline on one virtual record) but
        # keep the request, which the run's own end serves (see ``refresh_intent``).
        intent_id = user_forced_intent_id() if refresh_intent.write_enabled() and not stages else None
        fetch_exclude = [] if intent_id else exclude_statuses
        if stages and RETRYABLE_STAGES[stages[0]] is None:
            await self._rerun_stage_by_state(
                connector, connector_id, org_id, user_key, stages,
                status_filters or [ProgressStatus.FAILED.value], exclude_statuses, batch_size,
            )
            return
        # Past the branch above, a stage's selector is a record field.
        status_field = (RETRYABLE_STAGES[stages[0]] if stages else None) or HeadlineField.INDEXING

        while True:
            if record_id is not None:
                # Mode 1: Reindex a folder and its children
                records = await self.graph_provider.get_records_by_parent_record(
                    parent_record_id=record_id,
                    connector_id=connector_id,
                    org_id=org_id,
                    depth=depth,
                    user_key=None,
                    limit=batch_size,
                    status_filters=status_filters,
                    after_key=after_key,
                    exclude_statuses=fetch_exclude,
                )
            elif record_group_id is not None:
                # Mode 2: Reindex records in a record group
                records = await self.graph_provider.get_records_by_record_group(
                    record_group_id=record_group_id,
                    connector_id=connector_id,
                    org_id=org_id,
                    depth=depth,
                    user_key=None,
                    limit=batch_size,
                    status_filters=status_filters,
                    after_key=after_key,
                    exclude_statuses=fetch_exclude,
                )
            else:
                # Mode 3: Reindex by status
                records = await self.graph_provider.get_records_by_status(
                    org_id=org_id,
                    connector_id=connector_id,
                    status_filters=status_filters,
                    limit=batch_size,
                    after_key=after_key,
                    exclude_statuses=fetch_exclude,
                    is_placeholder=False,
                    status_field=status_field.value,
                )

            fetched_count = len(records)
            fetches += 1
            last_id = records[-1].id if records else None
            records = [r for r in records if not r.is_placeholder]
            # The children a user may reindex are the ones the permission model
            # lets them access, not the providers' own user filter.
            if user_key is not None and records:
                allowed = (await self.graph_provider.check_access(
                    user_key, org_id, node_ids=[r.id for r in records],
                )).node_ids
                records = [r for r in records if r.id in allowed]
            # Ahead of both the stage re-run and the status reset, so no mode queues what the filters leave out.
            records = await _records_in_scope(self.graph_provider, connector, connector_id, records, self.logger)

            if not records:
                if not last_id or fetched_count < batch_size:
                    break
                after_key = last_id
                continue

            self.logger.debug(f"Processing batch of {len(records)} records (after_key: {after_key})")

            # Advance the cursor from the last row of the batch, before doing any
            # work: a record that fails and flips back into the filter must not be
            # picked up again by this run. Taking it from anything other than the
            # final row would rewind the cursor and re-fetch the batch forever.
            if not last_id:
                self.logger.error(
                    f"Last record of batch has no usable id - stopping reindex for "
                    f"{connector_id}; cannot advance the cursor safely"
                )
                break
            after_key = last_id

            if stages:
                # Only the stages re-run: the record stays searchable and its indexing
                # status is untouched, and the connector is not asked to re-fetch it.
                # Each record is bound to its revision, so one re-indexed before its event is
                # handled is left to that revision's stages. The revision is read together with
                # a re-check of the selection: a record that left it since is not re-run.
                revisions = await self.graph_provider.get_record_content_revs(
                    [r.id for r in records], status_field=status_field.value,
                    statuses=status_filters or [], exclude_indexing_statuses=exclude_statuses,
                )
                records = [r for r in records if r.id in revisions]
                if records:
                    await connector.data_entities_processor.reindex_existing_records(
                        records, stages=stages, stage_revisions=revisions,
                    )
                total_processed += len(records)
                if fetched_count < batch_size:
                    break
                continue

            # Connectors that publish via on_new_records drop AUTO_INDEX_OFF records;
            # reindex is an explicit user action, so clear that in memory too.
            # A folder has nothing to index: indexing marks it COMPLETED, and some
            # connectors never publish it at all, so NOT_STARTED would stick forever.
            if intent_id:
                records, kept = await EventService._keep_request_of_running_records(self, records, intent_id)
                total_processed += kept
                if not records:
                    if fetched_count < batch_size:
                        break
                    continue
            await EventService._clear_status_before_publish(self, records, intent_id)

            batch_error: Exception | None = None
            withheld: set[str] = set()
            # A small selection a user asked for (a record, a folder or a record group whose whole selection came in
            # one fetch) goes ahead of the backlog, on the priority topic; a connector-wide reindex never does.
            small_selection = (record_id is not None or record_group_id is not None) and fetches == 1 and fetched_count < batch_size
            async with unless_synced_since(self.graph_provider, connector_id) as stamp:
                try:
                    # A permission read the licence gate skipped is never written as read, even if the licence
                    # returns partway through the batch.
                    with permission_skip_scope(), reindex_withhold_scope() as withheld, (
                            priority_reindex() if small_selection else contextlib.nullcontext()):
                        await connector.reindex_records(records)
                except Exception as error:
                    if not stamp.tripped:
                        batch_error = error
            if stamp.tripped:
                self.logger.debug(f"A sync of {connector_id} ran during this reindex batch; its newer writes stand over the batch's")
            elif batch_error is not None:
                # One batch that fails (a source call, a lookup the connector makes) must not leave every later batch
                # unvisited. Its records still NOT_STARTED are reindexed as stored, and the run still ends as failed.
                failed_batches += 1
                first_error = first_error or batch_error
            if stamp.tripped or batch_error is not None:
                # A refused write can stop the connector before it publishes the rest of the batch: what is still
                # NOT_STARTED is reindexed as stored, which after a sync is the sync's newer state.
                requeued: int | None = None
                try:
                    with priority_reindex() if small_selection else contextlib.nullcontext():
                        requeued = await EventService._requeue_not_started(self, connector, records, withheld)
                except Exception as requeue_error:
                    if batch_error is None:
                        # Records left NOT_STARTED with no event: the run must not end as complete.
                        failed_batches += 1
                        first_error = first_error or requeue_error
                    error_class.log_failure(
                        self.logger, "reindex.batch_requeue_failed", requeue_error, include_error_text=False,
                        connector_id=connector_id, records=len(records),
                    )
            if batch_error is not None:
                error_class.log_failure(
                    self.logger, "reindex.batch_failed", batch_error, include_error_text=False,
                    connector_id=connector_id, records=len(records), requeued=requeued,
                )

            total_processed += len(records)

            if fetched_count < batch_size:
                break

        if first_error is not None:
            raise ReindexBatchesFailed(failed_batches) from first_error
        self.logger.info(f"Completed reindex for {connector_name} {connector_id} connector. Total records processed: {total_processed}")

    async def _requeue_not_started(
        self, connector: BaseConnector, records: list[Record], withheld: set[str],
    ) -> int:
        """Reindex, as stored, the batch's records that are still NOT_STARTED (the connector stopped before publishing
        them), except those the connector withheld on purpose and still stored as the batch read them: a sync that
        wrote a newer version of a withheld record since is pending work of its own. Returns how many events reached
        the broker."""
        snapshot = {r.id: r for r in records}
        stored = await self.graph_provider.get_typed_records_batch([r.id for r in records], raise_on_error=True)
        left = [
            r for r in stored.values()
            if r is not None and r.indexing_status == ProgressStatus.NOT_STARTED.value
            and not (r.id in withheld and _same_source_version(snapshot.get(r.id), r))
        ]
        if not left:
            return 0
        return len(await connector.data_entities_processor.reindex_existing_records(left))

    async def _clear_status_before_publish(self, records: list[Record], intent_id: str | None) -> None:
        """Set the batch's records NOT_STARTED (a folder COMPLETED) before the connector publishes them.

        With ``intent_id`` (a Force reindex that stores its request) the request is written in the same statement as the
        NOT_STARTED status, before the publish: a publish that fails, or a message that is lost, leaves the record
        NOT_STARTED with the request on it, and the sweeps re-send it as that refresh.
        """
        for record in records:
            record.indexing_status = (
                ProgressStatus.COMPLETED.value if _is_folder(record)
                else ProgressStatus.NOT_STARTED.value
            )
        for status in (ProgressStatus.NOT_STARTED.value, ProgressStatus.COMPLETED.value):
            ids = [r.id for r in records if r.id and r.indexing_status == status]
            if not ids:
                continue
            if intent_id and status == ProgressStatus.NOT_STARTED.value:
                await self.graph_provider.update_indexing_status_for_record_ids(
                    ids, status, fields=refresh_intent.intent_fields(intent_id, get_epoch_timestamp_in_ms()),
                )
            else:
                await self.graph_provider.update_indexing_status_for_record_ids(ids, status)

    async def _keep_request_of_running_records(
        self, records: list[Record], intent_id: str,
    ) -> tuple[list[Record], int]:
        """Store a Force reindex's request on each record that is IN_PROGRESS, and return the records still to publish.

        A running record is not published (a second pipeline would start on its virtual record) and its status is not
        written: the request is the two intent fields and nothing else, and the run's own end serves it with a refresh.
        The status is read again after the write. A record whose run ended in between is handed back to the ordinary
        path (the run's end reads the intent after its terminal write, this read follows the intent write, so at least
        one side sees the other; both may, and a second event of one id is a no-op once the first has run).
        """
        running = {r.id for r in records if r.id and r.indexing_status == ProgressStatus.IN_PROGRESS.value}
        if not running:
            return records, 0
        await self.graph_provider.update_record_fields_for_ids(
            sorted(running), refresh_intent.intent_fields(intent_id, get_epoch_timestamp_in_ms()),
        )
        ended: set[str] = set()
        for record_id in sorted(running):
            doc = await self.graph_provider.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
            if doc is not None and doc.get("indexingStatus") != ProgressStatus.IN_PROGRESS.value:
                ended.add(record_id)
        kept = running - ended
        if kept:
            self.logger.debug("Kept the Force reindex request of %d record(s) that are running; each is refreshed when its run ends", len(kept))
        return [r for r in records if r.id not in kept], len(kept)

    async def _rerun_stage_by_state(
        self,
        connector: BaseConnector,
        connector_id: str,
        org_id: str,
        user_key: str | None,
        stages: list[str],
        statuses: list[str],
        exclude_indexing_statuses: list[str],
        batch_size: int,
    ) -> None:
        """Re-run ``stages`` for records selected by their stage state: one keyset pass over the
        connector's states in each status, ``batch_size`` states a page.

        The cursor is the state key, so a page reads at most ``batch_size`` states however many
        match. Records a page could not be built for are skipped; a page whose records could
        not be read at all raises, rather than being passed over as empty.
        """
        stage = stages[0]
        total = 0
        for status in dict.fromkeys(statuses):
            after_key: str | None = None
            while True:
                page = await self.graph_provider.get_stage_states_with_records(
                    org_id, connector_id, stage, status,
                    limit=batch_size, after_key=after_key,
                    exclude_indexing_statuses=exclude_indexing_statuses,
                )
                if not page:
                    break
                after_key = page[-1][0]
                keys = list(dict.fromkeys(k for _, record_keys in page for k in record_keys))
                revisions = {k: stage_state_rev(state) for state, record_keys in page for k in record_keys}
                typed = (
                    await self.graph_provider.get_typed_records_batch(keys, raise_on_error=True)
                    if keys else {}
                )
                records = [typed[k] for k in keys if k in typed and not typed[k].is_placeholder]
                if user_key is not None and records:
                    allowed = (await self.graph_provider.check_access(
                        user_key, org_id, node_ids=[r.id for r in records],
                    )).node_ids
                    records = [r for r in records if r.id in allowed]
                records = await _records_in_scope(self.graph_provider, connector, connector_id, records, self.logger)
                if records:
                    self.logger.debug(
                        f"Re-running {stages} for {len(records)} records ({stage} {status}, after {after_key})"
                    )
                    await connector.data_entities_processor.reindex_existing_records(
                        records, stages=stages, stage_revisions=revisions
                    )
                    total += len(records)
                if len(page) < batch_size:
                    break
        self.logger.info(f"Re-ran {stages} for {total} records of connector {connector_id}")

    def _delete_notices(self) -> DeleteNotices:
        return DeleteNotices(self.app_container.kafka_service(), self.logger)

    async def _release_storage(
        self,
        cleanup_helper: StorageCleanupHelper,
        config_service: ConfigurationService,
        org_id: str,
        connector_id: str,
        *,
        keep_credentials: bool = False,
    ) -> None:
        """``keep_credentials``: they are keyed by the connector alone, so an id another org holds keeps them."""
        try:
            await release_connector_storage(
                self.logger, cleanup_helper, config_service,
                org_id=org_id, connector_id=connector_id,
                org_config_service=None if keep_credentials else self._config_service_for(org_id),
                notices=self._delete_notices(),
            )
        finally:
            await cleanup_helper.close()

    async def _send_cleanup_events(self, connector_id: str, events: list[dict[str, Any]]) -> None:
        """Publish a deleted connector's vector-cleanup events (failures logged, never raised), then free its lane."""
        published = 0
        for event in events:
            try:
                await self.app_container.messaging_producer.send_message(
                    topic="record-events",
                    message=event,
                )
                published += 1
            except Exception as kafka_err:
                log_cleanup_publish_failure(
                    self.logger, event, f"connector {connector_id}", kafka_err
                )
        if events:
            level = self.logger.info if published == len(events) else self.logger.error
            level(
                f"Published {published}/{len(events)} vector-cleanup event(s) "
                f"for connector {connector_id}"
            )
        await free_lane_of_deleted_connector(self.logger, connector_id)

    async def _run_connector_deleted_hook(self, org_id: str, connector_id: str) -> None:
        """The edition's cleanup once a connector's graph rows are gone. A failure is logged, never raised:
        the next connector delete of the org heals what it would have cleaned."""
        # Imported when used: the edition module loads every service of the edition.
        from app.edition_services import connector_deleted_hook
        try:
            hook = connector_deleted_hook(self.app_container)
            if hook is not None:
                await hook(org_id, connector_id)
        except Exception as e:
            self.logger.error(f"connector_deleted_hook failed for connector {connector_id}: {e}")

    def _cancel_token_refresh(self, connector_id: str) -> None:
        """Stop this process's token refresh timer; a timer on another process finds the connector DELETING and saves nothing."""
        # Imported when used: the startup service loads every token service, which this module does not otherwise need.
        from app.connectors.core.base.token_service.startup_service import (
            startup_service,
        )
        try:
            refresh_service = startup_service.get_token_refresh_service()
            if refresh_service is not None:
                refresh_service.cancel_connector_refresh(connector_id)
        except Exception as e:
            self.logger.warning(f"Could not cancel the token refresh of connector {connector_id}: {e}")

    async def _handle_delete(self, connector_name: str, payload: dict[str, Any]) -> bool:
        """Start the connector's delete in the background and acknowledge its event.

        Acknowledged before it ran, as a reindex is: a delete can take hours, this handler is awaited inline by the
        consumer, and a message left open that long is handed to a second consumer, which would run it again. That the
        delete ends rests on the storage-release intent its request recorded: the storage-release loop starts every one
        nobody is running.
        """
        org_id = payload.get("orgId")
        connector_id = payload.get("connectorId")
        if not org_id or not connector_id:
            self.logger.error("'orgId' and 'connectorId' are required in the delete payload")
            return False
        await connector_delete_task_manager.start_if_idle(
            _delete_task_key(org_id, connector_id),
            self._run_delete(_DeleteRun(org_id, connector_id, connector_name, payload)),
        )
        return True

    async def _run_delete(self, run: _DeleteRun) -> None:
        """One run of a connector's delete, until its rows are gone and cleaned up after, the connector is put back, or
        the storage-release loop has it for a later turn."""
        try:
            async with contextlib.AsyncExitStack() as held:
                async with _delete_turn(run.org_id):
                    # Taken when the turn comes, so another replica can take over a delete that only waits here.
                    if not await held.enter_async_context(self._delete_lease(run)):
                        return
                    with statement_limit(CONNECTOR_DELETE_STATEMENT_SECONDS):
                        outcome = await self._delete_rows(run)
                # After the turn: what follows can take hours and hardly touches the graph.
                if outcome is _DeleteOutcome.ROWS_GONE:
                    await self._clean_up_after_delete(run)
            if outcome is _DeleteOutcome.FAILED:
                # Only the records the graph no longer holds are redacted. A task of its own: a connector that was put back takes
                # events again, and the next run of a delete that goes on need not wait for this.
                await connector_delete_task_manager.start_if_idle(
                    f"{_delete_task_key(run.org_id, run.connector_id)}:text",
                    settle_after_delete(self.app_container.config_service(), self.graph_provider, self.logger, run.redaction_keys),
                )
        finally:
            _restored_here.discard((run.org_id, run.connector_id))

    @contextlib.asynccontextmanager
    async def _delete_lease(self, run: _DeleteRun) -> AsyncIterator[bool]:
        """Taken only when nobody holds it, so one process works on a delete. Named as a finisher's: a delete event of an
        earlier version takes over any other lease."""
        # The service-wide store, not the org's: the reconcilers read what is written here back without knowing which org a key belongs to.
        config_service = self.app_container.config_service()
        async with hold_delete_lease(
            config_service, run.connector_id, f"{FINISHER_OWNER}{run.id}", self.logger, exclusive=True,
        ) as ours:
            if not ours:
                self.logger.info("Connector delete left to whoever holds its lease | org=%s connector=%s", run.org_id, run.connector_id)
            yield ours

    async def _delete_rows(self, run: _DeleteRun) -> _DeleteOutcome:
        """Try the graph delete until it is through. The connector stays DELETING between the tries; it is put back only
        once the last one failed, and only if none deleted anything."""
        for wait_s in (*_DELETE_TRY_WAITS_S, None):
            try:
                gone = await self._try_delete(run)
                return _DeleteOutcome.ROWS_GONE if gone else _DeleteOutcome.NOT_WANTED
            except Exception as e:
                error_class.log_failure(
                    self.logger, "connector_delete.try_failed", e, include_error_text=False,
                    level=logging.WARNING if wait_s is not None else logging.ERROR,
                    org_id=run.org_id, connector_id=run.connector_id, retry_in_s=wait_s,
                )
            if wait_s is not None:
                await asyncio.sleep(wait_s)
        if not await self._put_back(run):
            await self._postpone_delete(run)
        return _DeleteOutcome.FAILED

    async def _try_delete(self, run: _DeleteRun) -> bool:
        """One try. True once the graph rows are gone, False when there is nothing (more) to delete. Raises when it failed."""
        config_service = self.app_container.config_service()
        org_id, connector_id = run.org_id, run.connector_id
        run.intent = intent = await read_pending_storage_release(config_service, org_id, connector_id) or {}
        # Before anything is stopped, recorded or deleted: not every store scopes this read by org.
        run.app = app = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        run.elsewhere = app is None and await exists_in_any_org(self.graph_provider, connector_id)
        if (run.elsewhere and not intent) or (app and await held_by_another_org(self.graph_provider, connector_id, app, org_id)):
            self.logger.error("Connector delete refused: the connector is another org's | org=%s connector=%s", org_id, connector_id)
            return False
        if app is None:
            return await self._resume_after_rows(run)
        if intent.get("state") == PUT_BACK:
            await self._restore(run)
            return False
        if not _delete_is_wanted(app, intent):
            # A late or repeated event: the connector was put back, and whoever asked was told so.
            self.logger.info("Connector delete stopped: the connector was put back | org=%s connector=%s", org_id, connector_id)
            if intent.get("state"):
                await clear_pending_storage_release(config_service, intent)
            return False
        if not intent.get(KEYS):
            # Asked for by an earlier version, or by a request that could not say whether it had marked the connector. An
            # earlier version that recorded an intent may have deleted something already.
            await record_pending_storage_release(
                config_service, org_id=org_id, connector_id=connector_id, state=DELETE_BEGUN if intent else ASKED,
                previousIsActive=bool(run.payload.get("previousIsActive", False)), untold=not intent,
                **intent_fields(app, run.payload.get("initiatedBy")),
            )
            run.intent = intent = await read_pending_storage_release(config_service, org_id, connector_id) or {}

        await self._stop_work_on(org_id, connector_id, app)
        # A sync that was starting when the delete was asked for can have written its status over the mark.
        app = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        if app is not None and app.get("status") != APP_STATUS_DELETING:
            if not _delete_is_wanted(app, intent):
                raise RuntimeError(f"connector {connector_id} was put back while its delete was prepared")
            await mark_deleting(self.graph_provider, connector_id, app.get("status"), get_epoch_timestamp_in_ms())

        # Recorded before the graph rows go: a lost deleteConnectorEntities is then still reconciled by the indexing
        # service, and what indexing writes after the delete by this service. Each raises when it cannot be recorded.
        # A run puts its name on the intent (``begunBy``) after that: an earlier version's and a newer request have none.
        if (intent.get("state") == ASKED or not intent.get("begunBy")) and not run.recorded:
            await record_pending_entity_cleanup(
                config_service, org_id=org_id, connector_id=connector_id, connector_name=_stored_type(run.app) or run.connector_name,
            )
            await record_pending_late_write_sweep(
                config_service, self.graph_provider, org_id=org_id, connector_id=connector_id,
            )
            await record_source_removal(config_service, org_id=org_id, connector_id=connector_id, connector=run.app)
            run.recorded = True
        # shortcut: an indexing run already past the DELETING hold can still write its record's replay set
        # during the graph delete; that handful of keys lives out its 7-day TTL.
        record_ids = await connector_record_ids(
            self.graph_provider, config_service, self.logger, org_id, connector_id, raise_on_error=True,
        )
        # Before the graph rows go: nothing can list the records after. Raises when they cannot be recorded.
        run.redaction_keys = await record_redaction_intent(
            config_service, org_id=org_id, connector_id=connector_id, record_ids=record_ids,
            container_ids=await connector_container_ids(self.graph_provider, connector_id),
        )

        # The one gate between deleting and putting back: from here on no run puts the connector back. ``ROWS_GONE`` with the
        # connector still here is a graph restored from a backup; it is DELETING, so it is deleted again.
        nothing_gone_yet = intent.get("state") == ASKED
        if not await set_storage_release_state(
            config_service, intent, DELETE_BEGUN, expected=(None, ASKED, DELETE_BEGUN, ROWS_GONE), begunBy=run.id,
        ):
            raise RuntimeError(f"the delete of connector {connector_id} was settled by another run")
        if intent.get("untold"):
            # While the graph still says whom the connector is shared with. Whoever has the notice does not get it again.
            audience = await removal_audience(self.graph_provider, run.app, connector_id, actor_id=intent.get("initiatedBy"))
            await tell_of_removal(self.app_container, run.app, audience, org_id=org_id, connector_id=connector_id)
        try:
            result = await self.graph_provider.delete_connector_instance(connector_id=connector_id, org_id=org_id)
        finally:
            # Whether or not it finished, the cascade may have removed the app's grants.
            await notify_principals_changed(org_id)
        if result.get("success"):
            self.logger.info(
                f"Graph DB deletion complete for connector {connector_id}. "
                f"Records: {result.get('deleted_records_count', 0)}"
            )
            # Normally one connector-scoped event that ships no record ids at all; a connector whose points predate the
            # membership arrays falls back to chunked id lists. connectorName lets the consumer resolve which
            # collection(s) the data lives in under a per-connector-type strategy.
            run.cleanup_events = build_connector_cleanup_events(
                org_id=org_id,
                connector_id=connector_id,
                vector_membership_backfilled=result.get("vector_membership_backfilled", False),
                vector_membership_backfill_exhausted=result.get("vector_membership_backfill_exhausted", False),
                connector_name=result.get("connector_name"),
                # None (the graph did not say) reaches the entity cleanup as None.
                record_group_ids=result.get("record_group_ids"),
                virtual_record_ids=result.get("virtual_record_ids", []),
            )
            return True

        if nothing_gone_yet and not result.get("partial"):
            # Only this run's own mark: when its lease ran out meanwhile, another run may be deleting by now.
            await set_storage_release_state(config_service, intent, ASKED, expected=(DELETE_BEGUN,), where={"begunBy": run.id})
        if await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True) is None:
            # Gone all the same: the answer was lost, or an earlier version finished it.
            if not can_use_membership_cleanup(run.app or {}):
                self.logger.error("Connector predates the membership arrays; its untagged embeddings may persist")
            return await self._resume_after_rows(run)
        failed = RuntimeError(f"the graph delete of connector {connector_id} did not finish: {result.get('error')}")
        error_class.mark_error(failed, result.get("error_class"))
        raise failed

    async def _resume_after_rows(self, run: _DeleteRun) -> bool:
        """The rows are gone and this run did not see them go. True when what follows them is still owed; its events are
        built without the graph's answer, which changes nothing for an event that was sent before."""
        if not run.intent or run.intent.get("state") == ROWS_GONE:
            return False  # cleaned up after; what the intent may still owe is the storage-release loop's
        self.logger.warning(
            "Connector is already deleted from the graph; its cleanup goes on | org=%s connector=%s", run.org_id, run.connector_id,
        )
        run.cleanup_events = build_gone_connector_cleanup_events(
            org_id=run.org_id, connector_id=run.connector_id, connector_name=run.connector_type,
        )
        if not run.redaction_keys:
            run.redaction_keys = await record_redaction_intent(
                self.app_container.config_service(), org_id=run.org_id, connector_id=run.connector_id, record_ids=[],
            )
        return True

    async def _stop_work_on(self, org_id: str, connector_id: str, app: dict[str, Any]) -> None:
        """Stop any sync before the data underneath it is deleted.

        Local tasks are cancelled, a sync on another process gets a stop flag, and each gets a bounded wait: if it does
        not stop in time the delete goes on and says so, since a wedged owner would never release before its TTL."""
        await self._write_cache_marks(org_id, connector_id)
        # Clear the owed resync before stopping anything. The finalizer of
        # the sync we are about to cancel reads this flag and hands the
        # request back; that event would then arrive for a connector whose
        # rows are gone, fail to build, and be redelivered forever. The stop
        # endpoint clears it first for exactly this reason.
        try:
            # Only when set: a failed delete reverts and keeps this doc, and
            # main's strict Arango app schema rejects the field on rollback.
            if app.get(ConnectorStateKeys.PENDING_RESYNC):
                await self.graph_provider.update_node(
                    connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.PENDING_RESYNC: False},
                )
        except Exception as clear_err:
            self.logger.warning(f"Could not clear pendingResync for {connector_id} before delete: {clear_err}")

        # Side by side: each picks its runs and cancels them at once, so neither waits for the other, and none that begins later is
        # cancelled. ``wait``, not ``wait_for``: a run that does not end would hold ``wait_for`` too.
        coordinator = get_coordinator()
        stops = [reindex_task_manager.cancel_by_prefix(f"reindex:{connector_id}:")]
        if coordinator is not None:
            stops.insert(0, coordinator.cancel_and_wait(connector_id))
        stopping = asyncio.gather(*stops)
        wait_sec = stop_wait_sec(self.logger)
        done, _ = await asyncio.wait({stopping}, timeout=wait_sec)
        if done:
            stopping.result()
        else:
            self.logger.warning("Connector %s was still at work in this process after %ss; continuing anyway", connector_id, wait_sec)
        await self._await_sync_stop(connector_id, waited_here=not done)
        self._cancel_token_refresh(connector_id)

    async def _clean_up_after_delete(self, run: _DeleteRun) -> None:
        """What follows the graph rows. Every step can run again; a run that stops here is resumed by the storage-release loop."""
        config_service = self.app_container.config_service()
        org_id, connector_id = run.org_id, run.connector_id
        try:
            # First, so the search index is cleaned while the rest, which can take long, still runs.
            await self._send_cleanup_events(connector_id, run.cleanup_events)
            await notify_connector_deleted(connector_id, org_id)
            await self._run_connector_deleted_hook(org_id, connector_id)
            # The pushed files are the connector's own data. After the graph rows, so a connector that is put back still
            # has them; the intent keeps them owed, and without the owner they are found by the connector id.
            if run.connector_type == LOCAL_REPO_CONNECTOR_NAME and not await remove_mirror(
                config_service, self.logger, org_id, (run.app or run.intent).get("createdBy"), connector_id,
            ):
                raise RuntimeError(f"the pushed files of connector {connector_id} could not be removed")
            await self._remove_cache(org_id, connector_id)
            await set_storage_release_state(
                config_service, run.intent, ROWS_GONE, expected=(None, ASKED, DELETE_BEGUN),
            )
        except Exception as e:
            error_class.log_failure(
                self.logger, "connector_delete.cleanup_failed", e, include_error_text=False, org_id=org_id, connector_id=connector_id,
            )
            await self._postpone_delete(run)
            return
        self.logger.info(f"Async deletion complete for connector {connector_id}")
        # Side by side, since each can take hours. Shared content is handed over before the connector's storage goes, and
        # its credentials go with it; neither raises, and what they leave is retried.
        await asyncio.gather(
            self._release_storage(
                StorageCleanupHelper(self.logger, self.graph_provider, config_service), config_service, org_id, connector_id,
                keep_credentials=run.elsewhere,
            ),
            settle_after_delete(config_service, self.graph_provider, self.logger, run.redaction_keys),
        )

    async def _put_back(self, run: _DeleteRun) -> bool:
        """Put the connector back, if no run of this delete deleted anything. False when it is not back, or not yet."""
        connector_id = run.connector_id
        try:
            # An outage is not a refusal: with a graph that does not answer the delete goes on once it does.
            run.app = await self.graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
            if run.app is None or run.intent.get("previousIsActive") is None:
                return False
            # Every entry counts: a newer request may be ``ASKED`` beside an older one whose run has removed something.
            now = await read_pending_storage_release(self.app_container.config_service(), run.org_id, connector_id) or {}
            if now.get("state") != ASKED:
                return False
            if not await set_storage_release_state(
                self.app_container.config_service(), run.intent, PUT_BACK, expected=(ASKED,),
                putBackSeq=int(run.app.get("toggleSeq") or 0) + 1,
            ):
                return False
            await self._restore(run)
            return True
        except Exception as e:
            error_class.log_failure(
                self.logger, "connector_delete.not_put_back", e, include_error_text=False, org_id=run.org_id, connector_id=connector_id,
            )
            return False

    async def _restore(self, run: _DeleteRun) -> None:
        """Undo what the request did, tell whoever asked, and settle the intent. A run that finds it done by an earlier one,
        which may not have got further, does the rest again; people get the notice once."""
        org_id, connector_id = run.org_id, run.connector_id
        app, was_active = run.app or {}, bool(run.intent.get("previousIsActive"))
        # A put-back takes the next toggle number. So the request's own appDisabled, handled after it, does not turn the
        # connector off, and a later run sees whether it was done. The status cannot tell: a sync writes over the mark.
        stored = app.get("toggleSeq")
        toggle = int(stored or 0)
        number = int(run.intent.get("putBackSeq") or toggle + 1)
        restored = toggle == number
        if toggle < number:
            numbers = {"toggleSeq": number}
            if toggle and app.get("handedOffSeq") == toggle:
                numbers["handedOffSeq"] = number
            # Never an upsert: it would recreate a connector that is gone (MERGE on Neo4j).
            restored = connector_id in await self.graph_provider.update_nodes_if(
                CollectionNames.APPS.value,
                {connector_id: {"status": None, "isActive": was_active, **numbers, "updatedAtTimestamp": get_epoch_timestamp_in_ms()}},
                [Cond("status", NOT_NULL), Cond("toggleSeq", IS_NULL) if stored is None else Cond("toggleSeq", EQ, stored)],
            )
        if restored:
            self.logger.info(f"Reverted status for connector {connector_id}")
            # People use it again from here on, so an event that comes while the rest is done is a new one.
            _restored_here.add((org_id, connector_id))
            await self._clear_cache_marks(org_id, connector_id)
            if was_active:
                await self._queue_parked_records(org_id, connector_id, app)
            await self._delete_notices().reverted(
                org_id, app, run.intent.get("initiatedBy"), dedupe_key=f"connectorDeleteReverted:{connector_id}:{number}",
            )
        await clear_pending_storage_release(self.app_container.config_service(), run.intent)

    async def _queue_parked_records(self, org_id: str, connector_id: str, app: dict[str, Any]) -> None:
        """Turning the connector off for its delete parked its queued files; this queues them again, without a sync. Best
        effort: the stranded-record sweep sends what is left."""
        try:
            await self.app_container.messaging_producer.send_message(
                topic="entity-events",
                message={
                    "eventType": "appEnabled",
                    "payload": {
                        "orgId": org_id, "appGroup": app.get("appGroup"), "appGroupId": app.get("appGroupId"),
                        "connectorId": connector_id, "apps": [_stored_type(app)], "scope": app.get("scope"),
                        "syncAction": "none",
                    },
                    "timestamp": get_epoch_timestamp_in_ms(),
                },
            )
        except Exception as e:
            self.logger.warning("Parked records not queued again | connector=%s error=%s", connector_id, type(e).__name__)

    async def _postpone_delete(self, run: _DeleteRun) -> None:
        """Leave the delete to the storage-release loop, with one more failed attempt counted."""
        if run.intent:
            await postpone_storage_release(
                self.logger, self.app_container.config_service(), run.intent,
                now_ms=get_epoch_timestamp_in_ms(), notices=self._delete_notices(),
            )
