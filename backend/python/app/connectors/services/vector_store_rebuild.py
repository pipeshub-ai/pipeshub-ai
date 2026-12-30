"""Admin jobs: drop the records vector collection, or re-embed from blob."""

from __future__ import annotations

import asyncio
import os
from functools import partial
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    CollectionNames,
    EventTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.sync.sync_coordinator import get_coordinator
from app.connectors.core.sync.task_manager import reindex_task_manager
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.modules.indexing.copy_checksum import KEPT_BY_A_REBUILD
from app.modules.indexing.record_diagnostics import REBUILD_CLAIM, WriteKind
from app.modules.indexing.record_diagnostics import reference as run_reference
from app.services.graph_db.common.record_visibility import is_searchable_record
from app.services.messaging.config import Topic
from app.services.messaging.precision_check import VERDICT_KEY
from app.services.vector_db.collection_epoch import CollectionEpochs
from app.services.vector_db.collection_manifest import CollectionManifestStore
from app.services.vector_db.collections import CollectionType
from app.services.vector_db.rebuild_state import (
    JOB_LOCK_RENEW_INTERVAL_SECONDS,
    JOB_LOCK_TTL_SECONDS,
    PHASE_CHECKED,
    PHASE_DROPPING,
    PHASE_FAILED,
    PHASE_READY,
    RebuildJobLock,
    get_cleanup_phase,
    redis_from_config_service,
    set_cleanup_phase,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import CONNECTOR_OFF

if TYPE_CHECKING:
    from logging import Logger

    from app.connectors.services.kafka_service import KafkaService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.redis.connection_provider import RedisClient as Redis

TASK_KEY = "vector-store-rebuild"
PAGE_SIZE = 100
DEFAULT_DELETE_WAIT_SECONDS = 600
POLL_INTERVAL_SECONDS = 1.0
APP_STATUS_DELETING = "DELETING"

# Records a rebuild neither resets nor sends. IN_PROGRESS: its run writes its own points. EMPTY: the file has no text, so there is
# nothing to rebuild, and what is left in storage is the text it had before.
LEFT_OUT_OF_A_REBUILD = (ProgressStatus.IN_PROGRESS.value, ProgressStatus.EMPTY.value)

# Gate scan bounds: enough to look past a run of folder records without turning
# an admin request into a full table scan.
BUSY_SCAN_PAGE_SIZE = 100
BUSY_SCAN_MAX_PAGES = 20


class VectorStoreRebuildBusyError(Exception):
    """Cleanup or reindex is already running."""


def _delete_wait_seconds() -> int:
    raw = os.getenv("VECTOR_STORE_REBUILD_DELETE_WAIT_SECONDS")
    if raw is None:
        return DEFAULT_DELETE_WAIT_SECONDS
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_DELETE_WAIT_SECONDS


def _page_size() -> int:
    raw = os.getenv("VECTOR_STORE_REBUILD_PAGE_SIZE")
    if raw is None:
        return PAGE_SIZE
    try:
        return max(1, int(raw))
    except ValueError:
        return PAGE_SIZE


def _doc_key(doc: dict[str, Any] | None) -> str | None:
    if not doc:
        return None
    key = doc.get("_key") or doc.get("id")
    return str(key) if key else None


def _is_deleting(app: dict[str, Any]) -> bool:
    return app.get("status") == APP_STATUS_DELETING


async def list_rebuild_apps(
    graph_provider: IGraphDBProvider,
    org_id: str | None = None,
) -> list[tuple[str, str]]:
    """Return (org_id, connector_id) for every non-DELETING app.

    When ``org_id`` is set, only that organisation's apps are returned.
    Multi-tenant deployments must always pass ``org_id`` so one tenant's
    admin cannot trigger operations on another tenant's connectors.
    """
    pairs: list[tuple[str, str]] = []
    if org_id:
        org_ids = [org_id]
    else:
        orgs = await graph_provider.get_all_orgs(active=False)
        org_ids = [_doc_key(org) for org in (orgs or []) if _doc_key(org)]
    for oid in org_ids:
        apps = await graph_provider.get_org_apps(oid, active_only=False)
        for app in apps or []:
            if _is_deleting(app):
                continue
            connector_id = _doc_key(app)
            if connector_id:
                pairs.append((oid, connector_id))
    return pairs


async def _reset_app(
    graph_provider: IGraphDBProvider,
    connector_id: str,
) -> None:
    # AUTO_INDEX_OFF records stay parked: NOT_STARTED would hand them to the
    # stranded sweep, which fully indexes records the admin opted out of.
    await graph_provider.reset_indexing_status_for_connector(
        connector_id,
        ProgressStatus.NOT_STARTED.value,
        exclude_statuses=[*LEFT_OUT_OF_A_REBUILD, *KEPT_BY_A_REBUILD],
    )


async def _reset_apps(
    graph_provider: IGraphDBProvider,
    apps: list[tuple[str, str]],
) -> None:
    for _org_id, connector_id in apps:
        await _reset_app(graph_provider, connector_id)


async def _parked_record_has_index(graph_provider: IGraphDBProvider, record_id: str) -> bool:
    """Whether an AUTO_INDEX_OFF record has an indexed copy to rebuild.

    A virtualRecordId alone does not say so: "parse now" stores content under one
    without embedding it, and a re-embed would index what the admin opted out of.
    A publish would also mark a skipped record QUEUED for the stranded sweep.
    """
    doc = await graph_provider.get_document(
        record_id, CollectionNames.RECORDS.value, raise_on_error=True
    )
    return bool(doc) and is_searchable_record(doc)


async def _reindex_page(
    processor: DataSourceEntitiesProcessor,
    graph_provider: IGraphDBProvider,
    data_store_provider: Any,  # noqa: ANN401
    logger: Logger,
    records: list[Any],
) -> list[str]:
    """Publish one page of re-embed events; return the AUTO_INDEX_OFF records the job must report.

    A parked record is marked QUEUED *before* its event is sent: the busy gate counts only QUEUED
    and IN_PROGRESS, so an event waiting on a record still AUTO_INDEX_OFF would let a cleanup start
    under it. If the mark cannot be written, the event is not sent. Every write is a
    compare-and-swap, so a status written meanwhile by someone else stays.

    A record whose event was definitely not sent is parked again. One whose event may have been
    sent stays QUEUED, so that no cleanup starts while the event can still be consumed.
    """
    # An internal record gets no event by design.
    parked = [
        r.id for r in records
        if r.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value and not r.is_internal
    ]
    claimed: list[str] = []
    # Written with the claim and removed by any other status write; parking again requires it,
    # so that a QUEUED written by another request is left alone.
    claim_token = str(uuid4())
    published: set[str] = set()
    unconfirmed: set[str] = set()
    failed: list[str] = []
    sending = False
    try:
        if parked:
            try:
                claimed = await _claim_parked(graph_provider, parked, claim_token)
            except Exception:
                logger.exception("Failed to mark %d manual-indexing record(s) QUEUED; not sending them", len(parked))
                held_back = set(parked)
                records = [r for r in records if r.id not in held_back]
                # The write may have landed before it failed, so put these back too.
                claimed = parked
        if records:
            sending = True
            published = set(await processor.reindex_existing_records(
                records, vector_db_only=True, unconfirmed=unconfirmed
            ))
    except asyncio.CancelledError:
        if sending:
            # Cancelled during the send: any of them may have reached the broker.
            unconfirmed.update(parked)
        else:
            # Nothing was sent, and part of the claim may have landed; the token limits the rollback to it.
            claimed = parked
        raise
    finally:
        not_published = [record_id for record_id in parked if record_id not in published]
        if not_published:
            failed = await _park_unsent(
                graph_provider, logger, not_published,
                [record_id for record_id in claimed if record_id not in published | unconfirmed],
                claim_token,
            )
    return failed


async def _claim_parked(graph_provider: IGraphDBProvider, record_ids: list[str], claim_token: str) -> list[str]:
    """Mark the records that are still AUTO_INDEX_OFF QUEUED under ``claim_token``; return their ids."""
    rows = []
    for record_id in record_ids:
        stored = await graph_provider.get_document(
            record_id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        if not stored:
            continue
        now = get_epoch_timestamp_in_ms()
        updates = {
            "indexingStatus": ProgressStatus.QUEUED.value,
            "queuedAtTimestamp": now,
            **run_reference(stored, WriteKind.QUEUE, now),
            REBUILD_CLAIM: claim_token,
        }
        rows.append((record_id, updates, {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value}))
    if not rows:
        return []
    return await graph_provider.update_nodes_fields_if_match(CollectionNames.RECORDS.value, rows)


async def _park_unsent(
    graph_provider: IGraphDBProvider,
    logger: Logger,
    not_published: list[str],
    claimed: list[str],
    claim_token: str,
) -> list[str]:
    """Park the claimed records whose event was not sent again; return the unpublished ones that still exist."""
    if claimed:
        try:
            # Those of a turned-off connector first: the mark of that turn-off is set only by a write that has the status and the reason.
            for reason in ({"reason": CONNECTOR_OFF}, {}):
                await graph_provider.update_nodes_fields_if_match(
                    CollectionNames.RECORDS.value,
                    [
                        (
                            record_id,
                            {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, REBUILD_CLAIM: None, **reason},
                            {"indexingStatus": ProgressStatus.QUEUED.value, REBUILD_CLAIM: claim_token, **reason},
                        )
                        for record_id in claimed
                    ],
                )
        except Exception:
            # Left QUEUED: the busy gate holds cleanup back and the stranded sweep sends them.
            logger.exception("Failed to park %d unsent manual-indexing record(s) again", len(claimed))
    try:
        # Raises on a failed read, unlike get_existing_record_keys, which answers "none".
        existing = await graph_provider.get_existing_keys(CollectionNames.RECORDS.value, not_published)
    except Exception:
        logger.exception("Could not check %d unpublished manual-indexing record(s)", len(not_published))
        existing = set(not_published)
    return [record_id for record_id in not_published if record_id in existing]


class VectorStoreRebuildConflictError(Exception):
    """Indexing or sync work is still outstanding, so a rebuild would race it."""


# Records in these states have work in flight or queued behind them. Dropping the
# collection under them wipes points those runs already wrote, and they finish as
# COMPLETED with nothing indexed — a state nothing later repairs, because the
# status reset deliberately skips IN_PROGRESS.
PENDING_INDEXING_STATUSES = (
    ProgressStatus.IN_PROGRESS.value,
    ProgressStatus.QUEUED.value,
)


def _is_folder_record(record: Any) -> bool:
    """Folder records are graph scaffolding, never indexed.

    Tree-aware connectors (S3, Drive, Azure Blob) create them so children have a
    parent. They are persisted with the default QUEUED status and no indexing
    event ever follows, so they sit in QUEUED permanently — and they carry no
    embeddings at all. Counting them as outstanding work would block a rebuild
    for ever on the one category with nothing at stake.

    Mirrors the folder test in RecordEventHandler so both agree on what a folder
    is.
    """
    return getattr(record, "mime_type", None) in FOLDER_MIME_TYPES


async def precision_wait_in_force(config_service: Any) -> bool:  # noqa: ANN401
    """Whether indexing is, right now, handing back the events that write vectors because the embedding
    server's weight precision and the index disagree (the key expires on its own, so a stopped service is not "waiting")."""
    try:
        state = await config_service.get_config(VERDICT_KEY, use_cache=False, keep_in_cache=False)
    except Exception:
        return False
    return isinstance(state, dict) and state.get("mismatch") is True


async def find_busy_connectors(
    graph_provider: IGraphDBProvider,
    apps: list[tuple[str, str]],
    statuses: tuple[str, ...] = PENDING_INDEXING_STATUSES,
) -> list[str]:
    """Connector ids with real indexing work still queued or running.

    Pages rather than probing a single row, because folder records must be
    skipped and an unlucky first row would otherwise decide the answer. Bounded
    by BUSY_SCAN_MAX_PAGES: this is a gate, so it only needs to find *one*
    genuine record, and a connector whose first few hundred pending rows are all
    folders is not draining anything.
    """
    busy: list[str] = []
    for org_id, connector_id in apps:
        after_key: str | None = None
        for _ in range(BUSY_SCAN_MAX_PAGES):
            records = await graph_provider.get_records_by_status(
                org_id=org_id,
                connector_id=connector_id,
                status_filters=list(statuses),
                limit=BUSY_SCAN_PAGE_SIZE,
                after_key=after_key,
            )
            if not records:
                break
            if any(not _is_folder_record(r) for r in records):
                busy.append(connector_id)
                break
            last_id = records[-1].id
            if not last_id or len(records) < BUSY_SCAN_PAGE_SIZE:
                break
            after_key = last_id
    return busy


async def assert_no_indexing_in_flight(
    graph_provider: IGraphDBProvider,
    apps: list[tuple[str, str]],
    *,
    waiting_for_precision: bool = False,
) -> None:
    """Refuse a rebuild while indexing or a sync is still in flight.

    Both jobs mutate the vector store underneath the indexing pipeline. A cleanup
    can wipe points a concurrent run just wrote; a reindex and a live index of the
    same VRID can interleave their delete-then-upsert and leave duplicates. There
    is no ordering between the two paths, so the only safe answer is to decline.
    """
    coordinator = get_coordinator()
    running_syncs = coordinator.active_keys() if coordinator is not None else []
    if running_syncs:
        raise VectorStoreRebuildConflictError(
            "Connector sync is running "
            f"({', '.join(sorted(running_syncs)[:5])}). "
            "Wait for it to finish, then rebuild the search index again."
        )

    try:
        # While indexing waits for the embedding precision no text vector can be written (each batch is
        # checked against the index first), so a QUEUED record has not written anything this attempt and
        # runs after the drop. A record already IN_PROGRESS may have written some points and is still counted.
        busy = await find_busy_connectors(
            graph_provider, apps,
            (ProgressStatus.IN_PROGRESS.value,) if waiting_for_precision else PENDING_INDEXING_STATUSES,
        )
    except GraphQueryError as exc:
        # Fail closed: an unreadable listing is not evidence that nothing is
        # running, and a rebuild started on that assumption wipes points a live
        # indexing run just wrote.
        raise VectorStoreRebuildConflictError(
            "We could not check whether indexing is still running, so the "
            "vector store was not rebuilt. Please try again in a few minutes."
        ) from exc
    if busy:
        raise VectorStoreRebuildConflictError(
            "Records are still queued or being indexed for "
            f"{len(busy)} connector(s) ({', '.join(busy[:5])}). "
            "Wait for indexing to finish, then rebuild the search index again."
        )


async def _renew_lock_until_cancelled(
    lock: RebuildJobLock, logger: Logger
) -> None:
    """Hold the lease open while the job runs.

    The lease is deliberately short so a crashed job frees it quickly; that only
    works if a live job keeps renewing. Losing ownership means another replica
    took over, so stop renewing rather than fighting it.
    """
    while True:
        await asyncio.sleep(JOB_LOCK_RENEW_INTERVAL_SECONDS)
        try:
            if not await lock.refresh():
                logger.error(
                    "Vector-store job lost its lock; another replica may have "
                    "taken over. Stopping renewal."
                )
                return
        except Exception:
            logger.exception("Failed to renew vector-store job lock")


async def acquire_rebuild_lock(config_service: Any) -> tuple[RebuildJobLock, Redis]:
    redis = await redis_from_config_service(config_service)
    lock = RebuildJobLock(redis, ttl_seconds=JOB_LOCK_TTL_SECONDS, token=str(uuid4()))
    if not await lock.try_acquire():
        await redis.aclose()
        raise VectorStoreRebuildBusyError(
            "A search index cleanup or reindex is already running. Wait for it to finish, then try again."
        )
    return lock, redis


async def release_rebuild_lock(lock: RebuildJobLock, redis: Redis) -> None:
    try:
        await lock.release()
    finally:
        await redis.aclose()


async def _move_epochs_before_reset(config_service: Any, logger: Logger) -> None:  # noqa: ANN401
    """Make a new epoch current for every records collection the cleanup is about to drop.

    A record that is still being written when its status is reset can complete after that reset and before
    the collection is dropped; the drop then removes its vectors while it stays COMPLETED. With the epoch
    already moved, such a record's confirmation fails and it is handed back. The tokens are retired by the
    drop itself, once it is confirmed: retiring them here would hide points of a collection that was not dropped.
    A bump that cannot be written raises, before anything is reset.
    """
    epochs = CollectionEpochs(config_service, logger)
    for entry in await CollectionManifestStore(config_service, logger).list(fresh=True, strict=True):
        if entry.collection_type == CollectionType.RECORDS.value:
            await epochs.begin_reset(entry.name)


_RESET_AFTER_DROP_ATTEMPTS = 3
_RESET_AFTER_DROP_WAITS = (1.0, 2.0)


async def _reset_apps_after_drop(graph_provider: IGraphDBProvider, apps: list[tuple[str, str]], logger: Logger) -> None:
    """Reset the records again once the drop is confirmed.

    A record that began after the first reset can complete before the collection is dropped and then lose its points
    while it is marked indexed. Records still being written are skipped by the reset, as before. A reset that keeps
    failing is raised, and says that the drop itself succeeded: running the cleanup again is safe.
    """
    for attempt in range(_RESET_AFTER_DROP_ATTEMPTS):
        try:
            await _reset_apps(graph_provider, apps)
            return
        except Exception as exc:
            if attempt == _RESET_AFTER_DROP_ATTEMPTS - 1:
                raise RuntimeError(
                    "The search index was dropped and recreated, but the records could not be reset afterwards; "
                    "run the cleanup again to reset them"
                ) from exc
            logger.warning("Resetting the records after the drop failed (attempt %d); trying again", attempt + 1, exc_info=True)
            await asyncio.sleep(_RESET_AFTER_DROP_WAITS[min(attempt, len(_RESET_AFTER_DROP_WAITS) - 1)])


async def _ask_indexing(
    kafka_service: KafkaService, redis: Redis, *, org_id: str | None, user_id: str | None, check_only: bool,
) -> str:
    """Send indexing the drop, or with ``check_only`` the question whether it can succeed, and wait for the answer.

    Returns ``PHASE_CHECKED`` or ``PHASE_READY``; raises when indexing answers that it failed, or not at all.
    """
    await set_cleanup_phase(redis, PHASE_DROPPING)
    published = await kafka_service.publish_event(
        Topic.RECORD_EVENTS.value,
        {
            "eventType": EventTypes.DELETE_VECTOR_COLLECTION.value,
            "timestamp": get_epoch_timestamp_in_ms(),
            "payload": {
                "orgId": org_id,
                "requestedByOrgId": org_id,
                "requestedByUserId": user_id,
                **({"checkOnly": True} if check_only else {}),
            },
        },
    )
    if not published:
        raise RuntimeError("Failed to publish deleteVectorCollection")
    untouched = " No record was reset." if check_only else ""
    deadline = asyncio.get_running_loop().time() + _delete_wait_seconds()
    while asyncio.get_running_loop().time() < deadline:
        phase = await get_cleanup_phase(redis)
        if phase == PHASE_READY or (check_only and phase == PHASE_CHECKED):
            return phase
        if phase == PHASE_FAILED:
            raise RuntimeError("Indexing could not recreate the records collection." + untouched)
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
    raise TimeoutError("Timed out waiting for indexing to recreate the records collection." + untouched)


async def start_vector_store_cleanup(
    *,
    logger: Logger,
    config_service: Any,  # noqa: ANN401
    graph_provider: IGraphDBProvider,
    kafka_service: KafkaService,
    lock: RebuildJobLock,
    redis: Redis,
    org_id: str | None,
    user_id: str | None,
    apps: list[tuple[str, str]],
    waiting_for_precision: bool = False,
) -> None:
    renewal = asyncio.create_task(_renew_lock_until_cancelled(lock, logger))
    try:
        # Re-check immediately before the destructive step: the route's gate ran
        # before this job was scheduled, and a sync can start in between.
        await assert_no_indexing_in_flight(graph_provider, apps, waiting_for_precision=waiting_for_precision)
        await set_cleanup_phase(redis, PHASE_DROPPING)
        await _move_epochs_before_reset(config_service, logger)
        ask = partial(_ask_indexing, kafka_service, redis, org_id=org_id, user_id=user_id)
        # Asked first: a drop that cannot succeed must not cost a reset, which has every record processed again.
        # An indexing service from before the question drops at once and answers READY.
        if await ask(check_only=True) == PHASE_CHECKED:
            await _reset_apps(graph_provider, apps)
            await ask(check_only=False)
        logger.info("Vector-store collection recreate acknowledged")
        await _reset_apps_after_drop(graph_provider, apps, logger)
    except Exception:
        logger.exception("Vector-store cleanup failed")
        try:
            if await get_cleanup_phase(redis) in (PHASE_DROPPING, PHASE_CHECKED):
                await set_cleanup_phase(redis, PHASE_FAILED)
        except Exception:
            logger.exception("Failed to mark vector-store cleanup failed")
        raise
    finally:
        renewal.cancel()
        await release_rebuild_lock(lock, redis)


async def start_vector_store_reindex(
    *,
    logger: Logger,
    graph_provider: IGraphDBProvider,
    data_store_provider: Any,
    config_service: Any,
    lock: RebuildJobLock,
    redis: Redis,
    apps: list[tuple[str, str]],
) -> None:
    processor = DataSourceEntitiesProcessor(logger, data_store_provider, config_service)
    renewal = asyncio.create_task(_renew_lock_until_cancelled(lock, logger))
    try:
        await processor.initialize(org_agnostic=True)
        page_size = _page_size()
        exclude_statuses = list(LEFT_OUT_OF_A_REBUILD)
        seen_vrids: set[str] = set()
        failed_parked: list[str] = []
        for org_id, connector_id in apps:
            # Reset this app as we reach it rather than resetting every org
            # upfront: nothing consumes NOT_STARTED on its own, so a job that
            # dies partway would otherwise leave every un-published record
            # parked in that state with no path back.
            await _reset_app(graph_provider, connector_id)
            after_key: str | None = None
            while True:
                records = await graph_provider.get_records_by_status(
                    org_id=org_id,
                    connector_id=connector_id,
                    status_filters=None,
                    limit=page_size,
                    after_key=after_key,
                    exclude_statuses=exclude_statuses,
                    is_placeholder=False,
                )
                fetched_count = len(records)
                last_id = records[-1].id if records else None
                records = [r for r in records if not r.is_placeholder]
                if not records:
                    if not last_id or fetched_count < page_size:
                        break
                    after_key = last_id
                    continue
                if not last_id:
                    logger.error(
                        "Last record of vector-store reindex page has no id; "
                        "stopping connector %s",
                        connector_id,
                    )
                    break
                after_key = last_id
                # Multiple records can share a virtualRecordId (N:1 dedup).
                # Publishing a reindex event for each would re-embed the same
                # blob N times, racing on the delete→upsert window and leaving
                # duplicate points. Only the first record per VRID is needed.
                deduplicated = []
                for r in records:
                    vrid = getattr(r, "virtual_record_id", None)
                    if vrid and vrid in seen_vrids:
                        continue
                    if r.indexing_status == ProgressStatus.AUTO_INDEX_OFF.value:
                        if not vrid:
                            continue
                        try:
                            has_index = await _parked_record_has_index(graph_provider, r.id)
                        except Exception:
                            # One unreadable record must not leave all the later ones unpublished.
                            logger.exception("Could not read manual-indexing record %s", r.id)
                            failed_parked.append(r.id)
                            continue
                        if not has_index:
                            continue
                    if vrid:
                        seen_vrids.add(vrid)
                    deduplicated.append(r)
                if deduplicated:
                    failed_parked += await _reindex_page(
                        processor, graph_provider, data_store_provider, logger, deduplicated
                    )
                if fetched_count < page_size:
                    break
        # Raised after every connector had its turn, so one refused send does not leave the rest unpublished.
        if failed_parked:
            raise RuntimeError(
                f"The reindex could not re-embed, or confirm it sent, {len(failed_parked)} manual-indexing record(s) "
                f"({', '.join(failed_parked[:5])}); run the reindex again"
            )
    except Exception:
        logger.exception("Vector-store reindex failed")
        raise
    finally:
        renewal.cancel()
        await release_rebuild_lock(lock, redis)


async def schedule_vector_store_job_async(coro) -> bool:
    task = await reindex_task_manager.start_if_idle(TASK_KEY, coro)
    return task is not None
