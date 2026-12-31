import asyncio
import contextlib
import inspect
import logging
import math
import os
import time
from collections.abc import (
    AsyncGenerator,
    Awaitable,
    Callable,
    Coroutine,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, cast
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

import app.utils.runtime_threads  # must precede all ML library imports
from app import platform_events
from app.api.middlewares.request_log import install_request_logging
from app.api.validation_errors import input_free_422
from app.capacity.apply import adopt_claim
from app.capacity.cells import (
    CLAIM_ATTEMPTS,
    CLAIM_BACKOFF_S,
    CellClaim,
    cells_directory,
    directory_problem,
    process_claim,
    read_cells,
    write_cell,
)
from app.config.boot_keys import boot_guard
from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    EventTypes,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.core.base.data_processor.indexing_off_deindex import (
    manual_indexing_on,
)
from app.containers.indexing import initialize_container
from app.core.envelope import configure_from_config as configure_envelope
from app.core.org_context import (
    SystemContextNotAllowed,
    for_org,
    org_of,
    spawn_detached,
    system,
)
from app.core.org_jobs import all_org_ids, for_each_org
from app.edition import check_runtime_settings
from app.edition_containers import IndexingAppContainer
from app.edition_services import (
    configure_app,
    indexing_fairness,
    janitor_settings_config,
)
from app.events.dedup import will_promote_queued_copies
from app.exceptions.graph_db_exceptions import GraphIndexNotReady
from app.modules.artifacts.retention import RetentionReport, RevisionRetentionSweep
from app.modules.artifacts.store import NodeArtifactStore
from app.modules.indexing import keep_old_copy, record_status_metrics, refresh_intent
from app.modules.indexing.class_units_backfill import run_class_units_backfill
from app.modules.indexing.deleted_org import settle_deleted_org_records
from app.modules.indexing.duplicate_reconcile import (
    DuplicateReconciler,
    retry_pending_duplicate_reconciles,
)
from app.modules.indexing.embed_resume import EMBED_DELIVERY_ID, RESUME_DELIVERY_ID_KEY
from app.modules.indexing.entity_index_rebuild import run_entity_index_rebuild_loop
from app.modules.indexing.lane_upkeep import last_lane_report, run_lane_upkeep
from app.modules.indexing.named_entity_completion import (
    record_consumer_loop,
    run_named_entity_completion_loop,
)
from app.modules.indexing.named_entity_persist_retry import (
    retry_pending_named_entity_persists,
)
from app.modules.indexing.named_entity_sweep import run_named_entity_sweep_loop
from app.modules.indexing.points_repair import (
    MODE_OFF as REPAIR_MODE_OFF,
)
from app.modules.indexing.points_repair import (
    RepairSettings,
    repair_completed_without_points,
    vector_rebuild_running,
)
from app.modules.indexing.property_projection_sweep import (
    run_property_projection_sweep_loop,
)
from app.modules.indexing.rate_limit_deferral import (
    DEFERRAL_PENDING_FIELD,
    deferral_due,
    is_deferred_until_later,
)
from app.modules.indexing.record_index_projector_loop import (
    run_record_index_projector_loop,
)
from app.modules.indexing.record_label_repair import run_record_label_repair_loop
from app.modules.indexing.record_republish import (
    is_parked_duplicate,
    record_event,
    republish_eligible,
)
from app.modules.indexing.record_title_consumer import build_record_title_consumer
from app.modules.indexing.recovery_budget import (
    ExhaustedRecordSink,
    record_handback,
    recovery_exhausted,
    recovery_tracking_id,
)
from app.modules.indexing.replaced_content import send_clean_ups
from app.modules.indexing.scope_sweep_loop import run_scope_sweep_loop
from app.modules.indexing.symbol_unit_kind_backfill import (
    run_symbol_unit_kind_backfill_loop,
)
from app.modules.indexing.vector_membership_backfill import (
    run_vector_membership_backfill_loop,
)
from app.modules.indexing.waiting_backfill import (
    BackfillState,
    backfill_waiting_markers,
)
from app.modules.parsers.pdf.docling_processor import (
    set_resource_governor as set_docling_processor_governor,
)
from app.modules.parsers.pdf.pdf_rasterizer import (
    set_resource_governor as set_pdf_rasterizer_governor,
)
from app.modules.pipeline.followers import FOLLOWER_GROUP, FOLLOWER_TOPIC
from app.modules.pipeline.place_store import ConfigPlaceStoreBase
from app.plugins import load_plugins
from app.services.base_client import open_circuits
from app.services.distributed.interface import IDistributedLeaseManager
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    is_live_record,
)
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.services.graph_db.interface.graph_db_provider import (
    EXTRACTION_WAITING_KINDS,
    IGraphDBProvider,
)
from app.services.llm_gateway.embed_window import ProcessKeys
from app.services.llm_gateway.fleet_breaker import FleetBreaker, load_install_secret
from app.services.llm_gateway.fleet_hold import (
    TICK_SECONDS,
    HoldKeeper,
    run_hold_leader,
)
from app.services.llm_gateway.fleet_redis import (
    FleetRedis,
    bind_fleet_redis,
    fleet_redis_config,
    get_fleet_redis,
    open_fleet_redis,
)
from app.services.llm_gateway.gateway import get_llm_gateway
from app.services.llm_gateway.llm_window import StageSlots, process_window
from app.services.llm_gateway.rate_bucket import set_home_loop
from app.services.llm_gateway.trial_lease import get_trial_renewer
from app.services.llm_gateway.wire import hook_status as wire_hook_status
from app.services.messaging import consumer_concurrency
from app.services.messaging.backpressure import (
    get_default_backpressure_coordinator,
)
from app.services.messaging.config import (
    ConsumerType,
    Topic,
    get_message_broker_type,
    messaging_env,
)
from app.services.messaging.consumer_concurrency import PriorityLane, StageAdmission
from app.services.messaging.distributed_concurrency import (
    DistributedConcurrencyManager,
)
from app.services.messaging.interface.admin import IMessageAdmin
from app.services.messaging.kafka.utils.utils import KafkaUtils
from app.services.messaging.lanes.assignment import lane_assignments_in_use
from app.services.messaging.lanes.backlog import LaneBacklog
from app.services.messaging.membership import expect_groups
from app.services.messaging.messaging_factory import MessagingFactory
from app.services.messaging.precision_runtime import start_precision_check
from app.services.messaging.redis_streams.retention import ExternalStreamAges
from app.services.messaging.storage_protocol import tagged
from app.services.messaging.utils import MessagingUtils
from app.services.messaging.work_hold import work_held
from app.services.messaging.worker_loop import WorkerLoop
from app.services.parsing.remote_concurrency import remote_parse_concurrency
from app.services.redis.connection_provider_factory import uses_pg_state
from app.services.resource_governor import ResourceGovernor
from app.services.resource_governor.controller import run_for_health
from app.services.resource_governor.feedback import get_default_downstream_feedback
from app.services.resource_governor.record_wiring import (
    RecordMode,
    RecordSources,
    resolve_record_mode,
)
from app.services.resource_governor.shared_slots import shared_slots_directory
from app.services.resource_governor.signals import (
    get_default_lead_meter,
    get_default_vector_write_stats,
)
from app.services.resource_governor.yield_signal import YieldSignal
from app.utils import error_class, graph_call_metrics
from app.utils.concurrency import indexing_llm_stats
from app.utils.env_utils import bind_host, bind_port, uvicorn_worker_healthcheck_timeout
from app.utils.error_class import error_text
from app.utils.gc_startup import freeze_startup_heap
from app.utils.indexing_workers import indexing_worker_count
from app.utils.llm import is_local_cpu_embedding_configured
from app.utils.logger import install_log_redaction
from app.utils.loop_lag_monitor import LoopLagMonitor, loop_lag_monitor_from_env
from app.utils.loop_share import LoopShare
from app.utils.process_hardening import mark_process_non_dumpable
from app.utils.service_start import ServiceStart, StartGate, serve_while_starting
from app.utils.spool import spool_status
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import (
    CONNECTOR_OFF,
    CONNECTOR_REMOVED,
    RECOVERY_REQUEUED,
    RECOVERY_RETRY,
)
from harness_core.logs import HarnessLog
from harness_core.models.transports.prompt_cache import check_prompt_cache_settings

if TYPE_CHECKING:
    from pathlib import Path

    from app.modules.indexing.run import IndexingPipeline
    from app.modules.pipeline.runtime import PipelineRuntime
    from app.services.janitor.settings import TaskSettings
    from app.services.messaging.interface.producer import IMessagingProducer

_T = TypeVar("_T")


class CoordinationRunner(Protocol):
    def __call__(self, coro: Awaitable[_T]) -> Awaitable[_T]: ...

# Stop at load on a store setting this edition does not run.
check_runtime_settings()
check_prompt_cache_settings()

container = IndexingAppContainer.init("indexing_service")
container_lock = asyncio.Lock()


def attach_parse_admission_config(config_service: Any) -> bool:  # noqa: ANN401
    """Under ``PARSE_ADMISSION=classes`` read the admission numbers from the configuration store
    (``/services/indexing/parseAdmission``, live); otherwise nothing changes."""
    from app.modules.parse_engine import wiring as parse_wiring

    if not parse_wiring.classes_enabled():
        return False
    parse_wiring.attach_config_service(config_service)
    return True


async def get_initialized_container() -> IndexingAppContainer:
    """Dependency provider for initialized container"""
    if not hasattr(get_initialized_container, "initialized"):
        async with container_lock:
            if not hasattr(
                get_initialized_container, "initialized"
            ):  # Double-check inside lock
                await initialize_container(container)
                container.wire(modules=["app.modules.retrieval.retrieval_service"])
                setattr(get_initialized_container, "initialized", True)
    return container

def _enrichment_cut_short(record: dict[str, Any]) -> bool:
    """Indexed, with an enrichment that has not ended (and nothing else in flight)."""
    return (
        record.get("indexingStatus") == ProgressStatus.COMPLETED.value
        and record.get("extractionStatus") == ProgressStatus.IN_PROGRESS.value
        and record.get("parsingStatus") != ProgressStatus.IN_PROGRESS.value
    )


async def recover_in_progress_records(
    app_container: IndexingAppContainer,
    graph_provider: IGraphDBProvider,
    concurrency_manager: DistributedConcurrencyManager | None = None,
    coordination_runner: CoordinationRunner | None = None,
) -> None:
    """
    Recover records left in IN_PROGRESS after a crash/restart.

    Recovery is intentionally lightweight: it republishes each abandoned
    record and resets it to QUEUED under a per-record lease, then lets the
    normal consumer flow (parsing/indexing semaphores, backpressure, retry
    classification, circuit breaker) process it exactly like any other
    incoming record.

    This deliberately does NOT invoke the indexing pipeline inline: doing so
    would bypass the parsing/indexing semaphores and backpressure entirely —
    doubling load on the exact resources a just-restarted, possibly
    resource-constrained instance can least afford — and can race with a
    re-queued Kafka message for the same record that the live consumer is
    processing concurrently, causing double-processing. Records to recover
    are processed in parallel (5 at a time).
    """
    logger = app_container.logger()
    logger.debug("Checking for in-progress records to recover")

    # Semaphore to limit concurrent processing to 5 records
    semaphore = asyncio.Semaphore(5)
    # Track results for final summary
    results = {"requeued": 0, "skipped": 0, "exhausted": 0, "error": 0}
    total_records = 0
    # Carries the storage-protocol tag, so the owner of the lease that runs the orphan sweep is visibly a pod of this protocol
    recovery_owner = tagged(f"recovery:{uuid4().hex}")
    recovery_renewal_task: asyncio.Task[None] | None = None
    recovery_lock_held = False
    # Shared by both the single coordination lock ("recovery") and each
    # per-record lock ("record:<id>") acquired below — they don't need
    # different values, just distinct pool keys.
    recovery_lease_seconds = max(30.0, messaging_env.concurrency_lease_seconds)

    async def run_coordination(coro: Awaitable[_T]) -> _T:
        if coordination_runner is not None:
            return await coordination_runner(coro)
        return await coro

    try:
        # Reuse the retry producer set up in start_kafka_consumers (available on the
        # container by the time recovery runs) so recovery events go out on the
        # same producer as live retries.
        retry_producer = None
        retry_tracker = None
        exhausted_sink: ExhaustedRecordSink | None = None
        read_backlog: Callable[[], Awaitable[LaneBacklog]] | None = None
        consumers = getattr(app_container, "kafka_consumers", [])
        if consumers and len(consumers[0]) > 2:
            retry_producer = consumers[0][2]
            record_consumer = consumers[0][1]
            retry_tracker = getattr(record_consumer, "retry_manager", None)
            # The record handler, which the consumer reports abandoned messages to.
            sink = getattr(record_consumer, "disposition_sink", None)
            if callable(getattr(sink, "on_recovery_exhausted", None)):
                exhausted_sink = sink
            lane_backlog = getattr(record_consumer, "lane_backlog", None)
            if lane_backlog is not None:
                # Not through run_coordination: the consumer hops to the loop
                # that owns its broker client by itself, with its own timeout.
                # Read at most once per pass, shared by the sweep and the lane
                # upkeep below.
                read_backlog = _read_once(partial(lane_backlog, Topic.RECORD_EVENTS.value))
            if concurrency_manager is None:
                concurrency_manager = getattr(
                    record_consumer, "concurrency_manager", None
                )
            if coordination_runner is None:
                coordination_runner = getattr(
                    record_consumer, "_run_on_main_loop", None
                )

        if retry_producer is None:
            logger.warning(
                "No producer available; stale-record recovery is deferred"
            )
            return

        if concurrency_manager is not None:
            recovery_lock_held = await concurrency_manager.try_acquire(
                "recovery",
                recovery_owner,
                1,
                recovery_lease_seconds,
            )
            if not recovery_lock_held:
                logger.debug(
                    "Another indexing replica is running stale-record recovery"
                )
                return

            async def renew_recovery_lock() -> None:
                while True:
                    await asyncio.sleep(min(30.0, recovery_lease_seconds / 3))
                    renewed = await concurrency_manager.renew(
                        "recovery",
                        recovery_owner,
                        recovery_lease_seconds,
                    )
                    if not renewed:
                        raise RuntimeError("Lost stale-record recovery lease")

            recovery_renewal_task = asyncio.create_task(renew_recovery_lock())

        async def update_recovery_status(
            record_id: str,
            fields: dict[str, Any],
        ) -> None:
            updated = await graph_provider.update_node(
                record_id,
                CollectionNames.RECORDS.value,
                fields,
            )
            if not updated:
                raise RuntimeError(
                    f"Failed to persist recovery status for record {record_id}"
                )

        async def process_single_record(
            record: dict[str, Any], *, resume_enrichment: bool = False
        ) -> bool | None:
            """Reset one stuck record and re-queue it, with semaphore control.

            ``resume_enrichment``: the record is indexed and only its enrichment
            was cut short. It stays searchable; the republished event re-runs it
            (the handler does not skip an indexed record whose enrichment is
            IN_PROGRESS), and its completion promotes its queued duplicates.
            """
            async with semaphore:
                record_id = record.get("_key")
                record_name = record.get("recordName", "Unknown")
                reset_for_requeue = False
                published = False
                record_lock_held = False
                record_pool: str | None = None
                record_owner = f"{recovery_owner}:record:{uuid4().hex}"
                try:
                    if not record_id:
                        raise ValueError("Cannot recover a record without _key")

                    if concurrency_manager is not None:
                        record_pool = f"record:{record_id}"
                        record_lock_held = await concurrency_manager.try_acquire(
                            record_pool,
                            record_owner,
                            1,
                            recovery_lease_seconds,
                        )
                        if not record_lock_held:
                            return None

                    # Re-check current status regardless of distributed mode: the
                    # record could have completed between the initial scan and now
                    # (this coroutine only runs 5-at-a-time, so the gap can be
                    # seconds), and without this a single-instance deployment would
                    # reset an already-finished record back to QUEUED and reindex it.
                    latest_record = await graph_provider.get_document(
                        record_id,
                        CollectionNames.RECORDS.value,
                    )
                    if latest_record is not None and is_deferred_until_later(latest_record, get_epoch_timestamp_in_ms()):
                        # Handed back for a provider's wait since the scan read it: not stuck, and not finished either.
                        return None
                    if (
                        latest_record is not None
                        and not resume_enrichment
                        and latest_record.get("indexingStatus") == ProgressStatus.FAILED.value
                        and latest_record.get("parsingStatus") == ProgressStatus.IN_PROGRESS.value
                    ):
                        # A run that failed and left its parse marked running: the failure is the record's answer.
                        # Queueing it again ran it again on every pass, without end.
                        await update_recovery_status(record_id, {"parsingStatus": ProgressStatus.FAILED.value})
                        results["skipped"] += 1
                        return True
                    if latest_record is None:
                        still_stuck = False
                    elif resume_enrichment:
                        # Stale again, not merely cut short: a redelivery that
                        # is enriching it now has refreshed processingStartedAt.
                        still_stuck = _enrichment_cut_short(latest_record) and is_stale(latest_record)
                    else:
                        still_stuck = (
                            latest_record.get("indexingStatus") == ProgressStatus.IN_PROGRESS.value
                            or latest_record.get("parsingStatus") == ProgressStatus.IN_PROGRESS.value
                        )
                    if not still_stuck:
                        results["skipped"] += 1
                        return True
                    record = latest_record
                    record_name = record.get("recordName", "Unknown")

                    logger.debug(
                        f"Recovering stale record: {record_name} (ID: {record_id})"
                    )

                    # Check if connector is disabled or deleted. Not for a
                    # resumed enrichment: the record is searchable, and these
                    # branches would turn it AUTO_INDEX_OFF and strand its
                    # QUEUED copies. The republished event reaches the
                    # handler, which ends the enrichment and releases them.
                    connector_id = record.get("connectorId")
                    origin = record.get("origin")
                    if connector_id and origin == OriginTypes.CONNECTOR.value and not resume_enrichment:
                        # A failed read must not look like a deleted connector;
                        # raising leaves the row for the next pass.
                        connector_instance = await graph_provider.get_document(
                            connector_id, CollectionNames.APPS.value, raise_on_error=True
                        )
                        if not connector_instance:
                            logger.info(
                                f"Skipping recovery for record {record_id}: "
                                f"connector instance {connector_id} not found (possibly deleted)."
                            )
                            await update_recovery_status(
                                record_id,
                                {
                                    "parsingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
                                    "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
                                    "extractionStatus": ProgressStatus.AUTO_INDEX_OFF.value,
                                    "processingStartedAt": None,
                                    "reason": CONNECTOR_REMOVED,
                                },
                            )
                            # The refresh cannot run for a connector that is gone or off: its request ends here (only when it holds one).
                            await refresh_intent.clear_intent(
                                graph_provider, record_id, (refresh_intent.stored_intent(record) or (None,))[0]
                            )
                            results["skipped"] += 1
                            return True
                        if not connector_instance.get("isActive", False):
                            logger.info(
                                f"Skipping recovery for record {record_id}: "
                                f"connector instance {connector_id} is inactive."
                            )
                            # Update status to AUTO_INDEX_OFF and reason to connector is inactive
                            await update_recovery_status(
                                record_id,
                                {
                                    "parsingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
                                    "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
                                    "extractionStatus": ProgressStatus.AUTO_INDEX_OFF.value,
                                    "processingStartedAt": None,
                                    "reason": CONNECTOR_OFF,
                                },
                            )
                            # The refresh cannot run for a connector that is gone or off: its request ends here (only when it holds one).
                            await refresh_intent.clear_intent(
                                graph_provider, record_id, (refresh_intent.stored_intent(record) or (None,))[0]
                            )
                            results["skipped"] += 1
                            return True

                    recovered_intent = refresh_intent.live_intent(record, get_epoch_timestamp_in_ms())
                    tracking_id = recovery_tracking_id(record_id, record.get("version", 0), recovered_intent)
                    # Without a sink to end it (and move its queued copies on),
                    # the record is recovered with no budget, as before.
                    if exhausted_sink is not None and await recovery_exhausted(
                        retry_tracker, tracking_id, logger
                    ):
                        await exhausted_sink.on_recovery_exhausted(
                            record_id, resume_enrichment=resume_enrichment,
                            **({"intent_id": recovered_intent} if recovered_intent else {}),
                        )
                        logger.warning(
                            "Gave up recovering record %s (%s): it kept failing or "
                            "being cut off after it was re-queued",
                            record_id,
                            record_name,
                        )
                        results["exhausted"] += 1
                        return True

                    # Reconstruct the payload from the record data. With the
                    # connector id the event goes to its connector's own lane;
                    # without it every recovered record shared the default lane.
                    payload = {
                        "recordId": record_id,
                        "recordName": record.get("recordName"),
                        "orgId": record.get("orgId"),
                        "version": record.get("version", 0),
                        "connectorName": record.get("connectorName", Connectors.KNOWLEDGE_BASE.value),
                        "connectorId": record.get("connectorId"),
                        "extension": record.get("extension"),
                        "mimeType": record.get("mimeType"),
                        "origin": record.get("origin"),
                        "recordType": record.get("recordType"),
                        "virtualRecordId": record.get("virtualRecordId"),
                        # Failures of every recovery of this version share one budget.
                        "_retry_tracking_id": tracking_id,
                    }
                    if record.get(EMBED_DELIVERY_ID):
                        # A recovered record continues the run that was interrupted, so an
                        # embedding it left half done is resumed rather than started over.
                        payload[RESUME_DELIVERY_ID_KEY] = record[EMBED_DELIVERY_ID]
                    # A Force reindex the record still holds is recovered as that refresh (which also never resumes).
                    refresh_intent.with_intent(payload, record, get_epoch_timestamp_in_ms())

                    # Determine event type - default to NEW_RECORD for recovery
                    # Only treat as REINDEX if version > 0 AND virtualRecordId exists
                    # Otherwise, treat as NEW_RECORD (even if version > 0, the initial indexing might have failed)
                    version = int(payload.get("version", 0) or 0)
                    virtual_record_id = payload.get("virtualRecordId")

                    if version > 0 and virtual_record_id is not None:
                        event_type = EventTypes.REINDEX_RECORD.value
                        logger.debug(f"Treating as REINDEX_RECORD (version={version}, virtualRecordId={virtual_record_id})")
                    else:
                        event_type = EventTypes.NEW_RECORD.value
                        logger.debug(f"Treating as NEW_RECORD (version={version}, virtualRecordId={virtual_record_id})")

                    if resume_enrichment:
                        # A fresh start time keeps the next scans off it while
                        # the event waits; if the event is lost it ages out again.
                        reset_fields = {
                            "processingStartedAt": get_epoch_timestamp_in_ms(),
                            "reason": RECOVERY_REQUEUED,
                        }
                    else:
                        reset_fields = {
                            "parsingStatus": ProgressStatus.NOT_STARTED.value,
                            "indexingStatus": ProgressStatus.QUEUED.value,
                            "queuedAtTimestamp": get_epoch_timestamp_in_ms(),
                            "extractionStatus": ProgressStatus.NOT_STARTED.value,
                            "processingStartedAt": None,
                            "reason": RECOVERY_REQUEUED,
                        }

                    async def publish_recovery_event() -> None:
                        nonlocal published
                        await run_coordination(
                            retry_producer.send_event(
                                topic=Topic.RECORD_EVENTS.value,
                                event_type=event_type,
                                payload=payload,
                                key=str(record_id),
                            )
                        )
                        published = True
                        # Counted here, not after the status write: an event
                        # in the broker is a hand-back even if that write fails.
                        await record_handback(retry_tracker, tracking_id, logger)

                    if concurrency_manager is not None:
                        # The per-record lease keeps the consumer out until the
                        # reset completes. Publishing first avoids losing work
                        # if this process dies between the database write and send.
                        await publish_recovery_event()
                        await update_recovery_status(record_id, reset_fields)
                        reset_for_requeue = True
                    else:
                        await update_recovery_status(record_id, reset_fields)
                        reset_for_requeue = True
                        await publish_recovery_event()

                    logger.debug(
                        f"Re-queued stale record: {record_name} "
                        f"(event={event_type})"
                    )
                    results["requeued"] += 1
                    return True

                except Exception as e:
                    if reset_for_requeue and not published and record_id:
                        try:
                            await update_recovery_status(
                                record_id,
                                {
                                    "parsingStatus": record.get(
                                        "parsingStatus",
                                        ProgressStatus.NOT_STARTED.value,
                                    ),
                                    "indexingStatus": record.get(
                                        "indexingStatus",
                                        ProgressStatus.IN_PROGRESS.value,
                                    ),
                                    "extractionStatus": record.get(
                                        "extractionStatus",
                                        ProgressStatus.NOT_STARTED.value,
                                    ),
                                    "processingStartedAt": 0,
                                    "reason": RECOVERY_RETRY,
                                },
                            )
                        except Exception as restore_exc:
                            logger.error(
                                "Failed to restore stale status for %s after "
                                "recovery publish failure: %s",
                                record_id,
                                error_text(restore_exc),
                            )
                    logger.error(
                        f"Error recovering record {record_id}: {error_text(e)}"
                    )
                    results["error"] += 1
                    return False
                finally:
                    if (
                        record_lock_held
                        and record_pool is not None
                        and concurrency_manager is not None
                    ):
                        try:
                            await concurrency_manager.release(
                                record_pool,
                                record_owner,
                            )
                        except Exception as release_exc:
                            logger.warning(
                                "Failed to release recovery lease for record %s: %s",
                                record_id,
                                error_text(release_exc),
                            )

        cutoff_ms = (
            get_epoch_timestamp_in_ms()
            - int(messaging_env.stale_recovery_after_seconds * 1000)
        )
        # In distributed mode the per-record lease is normally the
        # authoritative liveness check (process_single_record skips rows an
        # active worker still owns) — but a Redis flush/failover can wipe
        # every lease while a worker is still genuinely mid-processing, and
        # try_acquire on a lease-less record would then look identical to a
        # truly abandoned one. Requiring at least one lease interval to have
        # elapsed since processingStartedAt closes that double-processing
        # window without reintroducing the full stale_recovery_after_seconds
        # wait distributed mode exists to avoid.
        distributed_cutoff_ms = (
            get_epoch_timestamp_in_ms()
            - int(messaging_env.concurrency_lease_seconds * 1000)
        )
        page_size = max(1, messaging_env.stale_recovery_page_size)

        def is_stale(record: dict[str, Any]) -> bool:
            if is_deferred_until_later(record, get_epoch_timestamp_in_ms()):
                # Handed back to the broker for a wait (a model provider's rate limit): its delayed message is the
                # wake-up, and a recovery event now would call the provider again before it said it can serve.
                return False
            started_at = record.get("processingStartedAt")
            if started_at is None:
                # Rows written before processingStartedAt was introduced are
                # crash leftovers and are recovered once during rollout.
                return True
            effective_cutoff_ms = (
                distributed_cutoff_ms if concurrency_manager is not None else cutoff_ms
            )
            try:
                return float(started_at) <= effective_cutoff_ms
            except (TypeError, ValueError):
                return True

        # One organisation at a time: its page read and each record's follow-up are bound to it. The orgId filter
        # keeps a store that scans globally from returning the same records for every org.
        # Every organisation, active or not: the scan this replaces was global, so a stuck record in any of them is still
        # recovered.
        try:
            org_ids = await _all_org_ids(graph_provider)
        except Exception as e:
            # Said once, and the organisation-scoped passes wait for the next one: a failed read is not an install with no organisations.
            logger.warning("Recovery pass skipped: the organisations could not be listed: %s: %s", type(e).__name__, e)
            org_ids = []
        deleted_orgs = await _deleted_org_ids(graph_provider, logger)
        for org_id in org_ids:
            try:
                with for_org(org_id, job="stale_recovery"):
                    if org_id in deleted_orgs:
                        # Its erase waits for these records, and a run of one can only fail and be queued again.
                        results["skipped"] += await settle_deleted_org_records(graph_provider, org_id, is_stale, logger)
                        continue
                    for status_field in ("indexingStatus", "parsingStatus", "extractionStatus"):
                        offset = 0
                        while True:
                            if (
                                recovery_renewal_task is not None
                                and recovery_renewal_task.done()
                            ):
                                recovery_renewal_task.result()

                            page = await graph_provider.get_documents_paginated(
                                CollectionNames.RECORDS.value,
                                skip=offset,
                                limit=page_size,
                                filters={
                                    status_field: ProgressStatus.IN_PROGRESS.value,
                                    "orgId": org_id,
                                },
                                sort_field="_key",
                                raise_on_error=True,
                            )
                            if not page:
                                break

                            resume_enrichment = status_field == "extractionStatus"
                            candidates = [
                                record
                                for record in page
                                if is_stale(record)
                                and not (
                                    status_field == "parsingStatus"
                                    and record.get("indexingStatus")
                                    == ProgressStatus.IN_PROGRESS.value
                                )
                                and (not resume_enrichment or _enrichment_cut_short(record))
                            ]

                            outcomes = await asyncio.gather(
                                *(
                                    process_single_record(record, resume_enrichment=resume_enrichment)
                                    for record in candidates
                                )
                            )
                            total_records += sum(outcome is not None for outcome in outcomes)
                            removed_from_result = sum(outcome is True for outcome in outcomes)

                            if len(page) < page_size:
                                break
                            # Successful recovery removes rows from this filtered result,
                            # so only advance over rows that remain in front of the cursor.
                            # Caveat: this only accounts for rows this page removed — a
                            # concurrent status change on a row from an *earlier* page
                            # (outside our control) can still shift the offset by one and
                            # skip or repeat a row; harmless since the loop reruns on the
                            # next stale_recovery_interval_seconds tick.
                            offset += len(page) - removed_from_result
            except Exception as exc:
                # A lost lease ends the pass; any other failure is this organisation's, and the later ones are still scanned.
                if recovery_renewal_task is not None and recovery_renewal_task.done():
                    raise
                _org_pass_failed(logger, "stale_recovery", org_id, exc)

        # The connectors that belong to no organisation (a legacy app with no org link and no orgId) are the sweeps' too: their records name
        # their org, and each org's walk reads only its own.
        unowned_connectors: list[str] = []
        owned_by_org: dict[str, list[str]] = {}
        if org_ids:
            try:
                unowned_connectors = await unowned_connector_ids(graph_provider, org_ids, page_size, owned_by_org)
            except Exception as exc:
                # Said, not silent: the records of those connectors wait for the next pass, which asks again.
                logger.warning("Could not list the connectors that belong to no organisation, so their waiting records are left for the next pass: %s", type(exc).__name__)

        # QUEUED records on a disabled connector are unreachable by the scan
        # above: it filters on IN_PROGRESS, and a QUEUED row has no
        # processingStartedAt to age out. Nothing else moves them either — the
        # event guard only fires for messages still in the broker — so without
        # this pass they sit in QUEUED for ever.
        #
        # Deliberately narrow: it only ever marks records whose connector is
        # gone or inactive. Re-queuing QUEUED rows for *live* connectors would
        # duplicate work, because a message for them may still be in the broker.
        queued_swept = 0
        for org_id in org_ids:
            try:
                with for_org(org_id, job="queued_sweep"):
                    queued_swept += await _sweep_queued_records_for_inactive_connectors(
                        graph_provider=graph_provider,
                        logger=logger,
                        page_size=page_size,
                        org_id=org_id,
                        unowned_connectors=unowned_connectors,
                        owned_connectors=owned_by_org.get(org_id),
                    )
            except Exception as exc:       # one organisation's failure does not stop the later ones
                _org_pass_failed(logger, "queued_sweep", org_id, exc)
        total_records += queued_swept

        # The counterpart for *live* connectors: a row whose event was lost or
        # never published is invisible to both the scan above and the sweep.
        # STRANDED_RECORD_REPUBLISH_AFTER_SECONDS=0 disables it.
        try:
            handoff_lost = (await _resolve_pipeline_runtime(app_container)).ingress.handoff_lost
        except Exception as exc:  # no stage runtime (a test container): no hand-off walk
            logger.warning("The lost-hand-off walk of the stranded sweep is off this pass: no stage runtime (%s)", type(exc).__name__)
            handoff_lost = None
        # The walk's share of the pass, and its place kept for the whole cluster.
        walk_store = ConfigWalkStore(app_container.config_service(), logger)
        walk_seconds = max(1.0, messaging_env.stale_recovery_interval_seconds) * HANDOFF_WALK_SHARE
        for org_id in org_ids:
            try:
                with for_org(org_id, job="stranded_republish"):
                    total_records += await _republish_stranded_records(
                        unowned_connectors=unowned_connectors,
                        owned_connectors=owned_by_org.get(org_id),
                        graph_provider=graph_provider,
                        logger=logger,
                        producer=retry_producer,
                        run_coordination=run_coordination,
                        concurrency_manager=concurrency_manager,
                        page_size=page_size,
                        read_backlog=read_backlog,
                        org_id=org_id,
                        handoff_lost=handoff_lost,
                        handoff_walk_store=walk_store,
                        handoff_budget_seconds=walk_seconds,
                        manual_indexing=lambda connector_id: manual_indexing_on(app_container.config_service(), connector_id),
                    )
            except Exception as exc:
                _org_pass_failed(logger, "stranded_republish", org_id, exc)

        # Copies attached while the live schema could not take the owed markers (a rolling update) carry none: once it can, mark them owed.
        await _repair_unmarked_copies(app_container, graph_provider, logger, org_ids)

        # The Force reindex requests whose event was lost, whatever status their record is in: the status cannot say.
        for org_id in org_ids:
            try:
                with for_org(org_id, job="refresh_intent_republish"):
                    total_records += await _republish_refresh_intents(
                        graph_provider=graph_provider,
                        logger=logger,
                        producer=retry_producer,
                        run_coordination=run_coordination,
                        concurrency_manager=concurrency_manager,
                        page_size=page_size,
                        org_id=org_id,
                        read_backlog=read_backlog,
                    )
            except Exception as exc:
                _org_pass_failed(logger, "refresh_intent_republish", org_id, exc)

        await _upkeep_lanes(
            graph_provider=graph_provider,
            read_backlog=read_backlog,
            logger=logger,
        )

        # A replaced text of a custom source is out of search from the moment its run ended without an index. Where the
        # clean-up of what it left failed or never ran, the consumer is asked to do it.
        async def _ask_to_clean_up(record_id: str, payload: dict[str, object]) -> None:
            await run_coordination(retry_producer.send_event(
                topic=Topic.RECORD_EVENTS.value, event_type=EventTypes.DEINDEX_RECORD.value, payload=payload, key=record_id,
            ))

        for org_id in org_ids:
            try:
                with for_org(org_id, job="replaced_copies"):
                    total_records += await send_clean_ups(graph_provider, org_id, _ask_to_clean_up, page_size=page_size)
            except Exception as exc:
                _org_pass_failed(logger, "replaced_copies", org_id, exc)

        # Vectors whose last referencing record was repointed elsewhere are
        # reachable from neither the record scan above nor the membership
        # backfill (both walk records, and this VRID has none). Left alone they
        # stay searchable for ever. See the sweep's docstring.
        try:
            pipeline = app_container.indexing_pipeline()
            if inspect.isawaitable(pipeline):
                pipeline = await pipeline
        except Exception as exc:
            pipeline = None
            logger.warning(f"Indexing pipeline unavailable for orphan sweep: {error_text(exc)}")
        if pipeline is not None:
            for org_id in org_ids:
                try:
                    with for_org(org_id, job="orphan_mapping_sweep"):
                        total_records += await _sweep_orphaned_virtual_record_mappings(
                            graph_provider=graph_provider,
                            pipeline=pipeline,
                            logger=logger,
                            page_size=page_size,
                            org_id=org_id,
                        )
                except Exception as exc:
                    _org_pass_failed(logger, "orphan_mapping_sweep", org_id, exc)
            await _clean_mappings_without_org(graph_provider=graph_provider, pipeline=pipeline, logger=logger, page_size=page_size)
            total_records += await _repair_records_without_points(
                app_container=app_container,
                graph_provider=graph_provider,
                pipeline=pipeline,
                producer=retry_producer,
                run_coordination=run_coordination,
                org_ids=org_ids,
                deleted_orgs=deleted_orgs,
                logger=logger,
            )

        # A primary whose handler could not copy its taxonomy to promoted
        # duplicates keeps duplicateReconcilePending; a redelivery finds
        # nothing QUEUED, so nothing else would retry it.
        try:
            event_processor = app_container.event_processor()
            if inspect.isawaitable(event_processor):
                event_processor = await event_processor
            total_records += await retry_pending_duplicate_reconciles(
                graph_provider=graph_provider,
                reconciler=DuplicateReconciler(
                    graph_provider=graph_provider,
                    sink=getattr(event_processor, "sink_orchestrator", None),
                    sync_vector_membership=event_processor.sync_vector_membership,
                    logger=logger,
                ),
                logger=logger,
                page_size=page_size,
            )
        except Exception as exc:
            logger.warning(f"Duplicate reconcile retry skipped this pass: {error_text(exc)}")

        # A named-entity graph write that failed after its own retries left the
        # record's last good entities in place and a retry marker for this pass.
        try:
            event_processor = app_container.event_processor()
            if inspect.isawaitable(event_processor):
                event_processor = await event_processor
            total_records += await retry_pending_named_entity_persists(
                graph_provider=graph_provider,
                sink=getattr(event_processor, "sink_orchestrator", None),
                logger=logger,
                page_size=page_size,
                concurrency_manager=concurrency_manager,
            )
        except Exception as exc:
            logger.warning(f"Named-entity persist retry skipped this pass: {error_text(exc)}")
        try:
            total_records += await _sweep_pipeline_stages(app_container, concurrency_manager, logger)
        except Exception as exc:
            logger.warning(f"Pipeline stage sweep skipped this pass: {error_text(exc)}")
        try:
            total_records += await _sweep_follower_copies(app_container, graph_provider, logger)
        except Exception as exc:
            logger.warning(f"Follower copy sweep skipped this pass: {error_text(exc)}")
        total_records += await _sweep_retired_revisions(
            app_container=app_container,
            graph_provider=graph_provider,
            logger=logger,
            lease_held=lambda: recovery_renewal_task is None or not recovery_renewal_task.done(),
            concurrency_manager=concurrency_manager,
        )
        total_records += await _sweep_stored_records(
            app_container=app_container,
            graph_provider=graph_provider,
            logger=logger,
            lease_held=lambda: recovery_renewal_task is None or not recovery_renewal_task.done(),
        )

        if total_records == 0:
            logger.debug("No stale in-progress records to recover")
            return

        logger.info(
            f"Recovery complete. Processed {total_records} stale record(s): "
            f"{results['requeued']} re-queued, {results['skipped']} skipped, "
            f"{results['exhausted']} given up, {results['error']} errors"
        )

    except Exception as e:
        logger.error(f"Error during record recovery: {error_text(e)}")
        # Don't raise - we want to continue starting the service even if recovery fails
        logger.warning("Continuing to start message consumers despite recovery errors")
    finally:
        if recovery_renewal_task is not None:
            recovery_renewal_task.cancel()
            await asyncio.gather(
                recovery_renewal_task,
                return_exceptions=True,
            )
        if recovery_lock_held and concurrency_manager is not None:
            try:
                await concurrency_manager.release("recovery", recovery_owner)
            except Exception as release_exc:
                logger.warning(
                    "Failed to release stale-record recovery lease: %s",
                    error_text(release_exc),
                )


def _org_pass_failed(logger: logging.Logger, job: str, org_id: str, exc: Exception) -> None:
    """One organisation's part of a pass failed: say so with its id, and let the later organisations run."""
    platform_events.emit("recovery.org_pass.finished", job=job, outcome="failed")
    logger.warning("Recovery pass %s failed for organisation %s; the later organisations still run: %s: %s", job, org_id, type(exc).__name__, exc)


async def _all_org_ids(graph_provider: IGraphDBProvider) -> list[str]:
    """Every organisation, active or not, read under a system context."""
    return await all_org_ids(graph_provider, "recovery_orgs")


async def _deleted_org_ids(graph_provider: IGraphDBProvider, logger: logging.Logger) -> set[str]:
    """The organisations whose node says they are deleted (``isActive`` false). A failed read is none: their records are
    then recovered as before, and the next pass looks again."""
    try:
        with system("recovery_orgs"):
            return {
                str(o.get("_key") or o.get("id"))
                for o in await graph_provider.get_all_orgs(active=False, raise_on_error=True) or []
                if isinstance(o, dict) and o.get("isActive") is False and (o.get("_key") or o.get("id"))
            }
    except Exception as e:
        logger.warning("Recovery could not list the deleted organisations: %s: %s", type(e).__name__, e)
        return set()


def _read_once(read: Callable[[], Awaitable[_T]]) -> Callable[[], Awaitable[_T]]:
    """``read``, run on first call only; later calls get the same answer or error."""
    outcome: list[tuple[_T | None, BaseException | None]] = []

    async def once() -> _T:
        if not outcome:
            try:
                outcome.append((await read(), None))
            except Exception as e:
                outcome.append((None, e))
        value, error = outcome[0]
        if error is not None:
            raise error
        return value  # type: ignore[return-value]

    return once


async def _upkeep_lanes(
    *,
    graph_provider: IGraphDBProvider,
    read_backlog: Callable[[], Awaitable[LaneBacklog]] | None,
    logger: logging.Logger,
) -> None:
    """Keep the Redis Streams lane map in step, when producers place by it.

    Never fails the recovery pass: the map only steers placement, and the
    next pass tries again.
    """
    assignments = lane_assignments_in_use(Topic.RECORD_EVENTS.value)
    if assignments is None:
        return
    # Read now, not at the start of the pass: the stale scan before this takes long, and an organisation created meanwhile has connectors with lanes.
    try:
        org_ids = await _all_org_ids(graph_provider)
    except Exception as e:
        logger.warning("Queue lane upkeep skipped this pass, the organisations could not be listed: %s: %s", type(e).__name__, e)
        return
    backlog: LaneBacklog | None = None
    if read_backlog is not None:
        try:
            backlog = await read_backlog()
        except Exception as e:
            # The sweep has already said so; upkeep only skips what needs it.
            logger.debug("Lane upkeep runs without the backlog this pass: %s", error_text(e))
    try:
        await run_lane_upkeep(
            assignments=assignments,
            graph_provider=graph_provider,
            backlog=backlog,
            logger=logger,
            org_ids=org_ids,
        )
    except Exception as e:
        logger.warning(
            "Queue lane upkeep failed this pass; it runs again next minute: %s: %s",
            type(e).__name__,
            e,
        )


# How much of virtualRecordToDocIdMapping one recovery tick will walk. Bounded
# because orphans are rare and every page costs a graph read; the cursor below
# carries the position forward so successive ticks cover the rest.
ORPHAN_SCAN_MAX_PAGES_PER_TICK = 4
# Between pages, while the indexing loop is busy (see LoopShare).
ORPHAN_SCAN_MAX_PAUSE_SECONDS = 5.0
# The key the walk of an org's mappings stopped after ("" = from the top): a keyset, so a page costs a page however many mappings there are
# and a mapping cleaned up behind the cursor shifts nothing.
_orphan_sweep_cursor: dict[str, str] = {}
# A VRID whose mapping was kept because another org still holds points on it is
# rechecked after this long, not every tick: until that org lets go, each pass
# would repeat the same no-op delete. Keyed by (org, VRID): on PostgreSQL each org
# has its own mapping row for a shared VRID. Per process, like the cursor.
ORPHAN_KEPT_RECHECK_SECONDS = 3600.0
_orphan_kept_until: dict[tuple[str, str], float] = {}



# Stage sweep thresholds: a claim unpublished this long is re-sent; a running job untouched
# this long (past the longest stage budget plus a lease term) is reclaimed once its lease is
# found free, or on age alone without distributed concurrency.
_STAGE_QUEUED_SWEEP_MS = 120_000
_STAGE_IN_PROGRESS_SWEEP_MS = 1_800_000
_STAGE_SWEEP_LIMIT = 200
_STAGE_SWEEP_OWNER = "pipeline-stage-sweeper"


async def _resolve_pipeline_runtime(app_container: IndexingAppContainer) -> "PipelineRuntime":
    runtime = app_container.pipeline_runtime()
    if inspect.isawaitable(runtime):
        runtime = await runtime
    return runtime


async def _sweep_pipeline_stages(
    app_container: IndexingAppContainer,
    concurrency_manager: IDistributedLeaseManager | None,
    logger: logging.Logger,
) -> int:
    """Re-publish stage jobs whose claim never reached the broker; reclaim ones whose worker is gone."""
    try:
        runtime = await _resolve_pipeline_runtime(app_container)
    except Exception as exc:
        logger.warning("Pipeline runtime unavailable for the stage sweep: %s", error_text(exc))
        return 0

    is_job_active: Callable[[str], Awaitable[bool]] | None = None
    if concurrency_manager is not None:
        manager = concurrency_manager

        async def job_lease_held(job_id: str) -> bool:
            # The stage consumer holds this lease while a job runs; if the sweeper can
            # take it, nobody is running the job.
            pool = f"record:job:{job_id}"
            if await manager.try_acquire(pool, _STAGE_SWEEP_OWNER, 1, 5.0):
                await manager.release(pool, _STAGE_SWEEP_OWNER)
                return False
            return True

        is_job_active = job_lease_held

    # The sweep reads every org's stale states; each state's follow-up binds its own org.
    try:
        with system("stage_sweep"):
            report = await runtime.coordinator.sweep(
                queued_older_than_ms=_STAGE_QUEUED_SWEEP_MS,
                limit=_STAGE_SWEEP_LIMIT,
                in_progress_older_than_ms=_STAGE_IN_PROGRESS_SWEEP_MS,
                is_job_active=is_job_active,
            )
    except GraphIndexNotReady:
        platform_events.emit("recovery.index_not_ready.skipped", sweep="stage_states")
        return 0          # the stage states' index is missing or populating: the sweep waits for the next pass (the provider said so, once)
    if report.republished or report.reclaimed:
        logger.info(
            "Pipeline stage sweep: %d re-published, %d reclaimed of %d scanned",
            report.republished, report.reclaimed, report.scanned,
        )
    return report.republished + report.reclaimed

async def _sweep_follower_copies(
    app_container: IndexingAppContainer, graph_provider: IGraphDBProvider, logger: logging.Logger
) -> int:
    """The copy sweep: duplicate copies still owing enrichment at their due time, one page per stage per org.
    Each copy is visited at most once (see ``app.modules.pipeline.followers``)."""
    try:
        runtime = await _resolve_pipeline_runtime(app_container)
    except Exception as exc:
        logger.warning("Pipeline runtime unavailable for the follower copy sweep: %s", error_text(exc))
        return 0
    visits = 0

    async def one_org(org_id: str) -> None:
        nonlocal visits
        visits += await runtime.follower_sweep.run_org(org_id)

    await for_each_org(graph_provider, "follower_copy_sweep", one_org, logger)
    return visits


# Pages of virtualRecordToDocIdMapping one recovery tick retires revisions over.
# Nothing here is urgent (the grace alone is a day), so a pass is spread over
# many ticks; the cursor carries it forward and restarts at the top at the end.
RETENTION_MAX_PAGES_PER_TICK = 4
_retention_cursor: str | None = None


async def _sweep_retired_revisions(
    *,
    app_container: IndexingAppContainer,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    lease_held: Callable[[], bool],
    concurrency_manager: IDistributedLeaseManager | None = None,
) -> int:
    """Retire artifact sets and stage states of revisions nothing reads any more.

    Under the recovery lease: stops at the next page or delete once it is lost,
    leaving the cursor on the page it had not finished. Each virtual record is
    retired under its holders' record leases, which a re-index holds.
    """
    global _retention_cursor  # noqa: PLW0603 - the cursor is per process by design

    grace_seconds = messaging_env.revision_retention_grace_seconds
    if grace_seconds <= 0:
        return 0
    try:
        blob_storage = app_container.blob_storage()
        if inspect.isawaitable(blob_storage):
            blob_storage = await blob_storage
    except Exception as exc:
        logger.warning("Blob storage unavailable for revision retention: %s", error_text(exc))
        return 0
    sweep = RevisionRetentionSweep(
        graph_provider,
        NodeArtifactStore(blob_storage, logger),
        logger,
        grace_ms=int(grace_seconds * 1000),
        leases=concurrency_manager,
    )
    total = RetentionReport()
    budget = messaging_env.revision_retention_tick_budget_seconds
    deadline = time.monotonic() + budget if budget > 0 else None
    pacer = LoopShare(max_pause_seconds=ORPHAN_SCAN_MAX_PAUSE_SECONDS)
    for _ in range(RETENTION_MAX_PAGES_PER_TICK):
        if not lease_held() or (deadline is not None and time.monotonic() >= deadline):
            break
        try:
            with system("revision_retention"):
                next_key, report = await sweep.run_page(
                    _retention_cursor, still_leader=lease_held, deadline=deadline
                )
        except Exception as exc:
            logger.warning("Revision retention skipped the rest of this pass: %s: %s", type(exc).__name__, exc)
            break
        total.add(report)
        if report.interrupted:
            break
        _retention_cursor = next_key
        if next_key is None or report.cut_short:
            break
        # A pause can last ORPHAN_SCAN_MAX_PAUSE_SECONDS; do not sleep through the deadline.
        if deadline is not None and deadline - time.monotonic() <= ORPHAN_SCAN_MAX_PAUSE_SECONDS:
            break
        await pacer.pause()
    if total.cut_short:
        logger.info(
            "Revision retention stopped early this pass (time budget or failures in a row); "
            "the next pass goes on from there"
        )
    if total.removed or total.failed:
        logger.info(
            "Revision retention: %d revision(s) and %d stage state(s) removed, %d revision(s) kept, "
            "%d virtual record(s) left whole for the trash, %d left for the next pass while a record "
            "was busy, %d failure(s), of %d scanned",
            total.revisions_deleted, total.stage_states_deleted, total.revisions_kept,
            total.skipped_trashed, total.skipped_busy, total.failed, total.scanned,
        )
    return total.removed


_stored_retention_cursor: str | None = None
_stored_stray_cursor: str | None = None


async def _sweep_stored_records(
    *,
    app_container: IndexingAppContainer,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    lease_held: Callable[[], bool],
) -> int:
    """Purge the documents stored writes replaced and the strays nothing names (see ``stored_retention``).

    Runs whether the flags are on or off, and regardless of revision retention. Pauses while the
    membership result is stale or lists a member that does not follow the stored-write protocol.
    """
    global _stored_retention_cursor, _stored_stray_cursor  # noqa: PLW0603 - the cursors are per process by design

    from app.modules.artifacts.stored_retention import (
        StoredRecordRetention,
        StoredRetentionReport,
    )
    from app.services.messaging.membership import MembershipVerdict, reader_for

    try:
        blob_storage = app_container.blob_storage()
        if inspect.isawaitable(blob_storage):
            blob_storage = await blob_storage
    except Exception as exc:
        logger.warning("Blob storage unavailable for stored-record retention: %s", error_text(exc))
        return 0
    reader = reader_for(app_container.config_service())

    # The last answer the sweep got: when it paused, the one that paused it.
    verdict = MembershipVerdict(False, (), "stale")

    async def membership() -> MembershipVerdict:
        nonlocal verdict
        if reader is not None:
            verdict = await reader.verdict()
        return verdict

    sweep = StoredRecordRetention(graph_provider, blob_storage, logger, membership=membership)
    total = StoredRetentionReport()
    for _ in range(RETENTION_MAX_PAGES_PER_TICK):
        if not lease_held():
            break
        try:
            with system("stored_retention"):
                next_key, report = await sweep.run_page(_stored_retention_cursor, still_leader=lease_held)
        except Exception as exc:
            logger.warning("Stored-record retention skipped the rest of this pass: %s: %s", type(exc).__name__, exc)
            break
        total.add(report)
        if report.interrupted or report.paused:
            break
        _stored_retention_cursor = next_key
        if next_key is None:
            break
    if not total.paused and not total.interrupted and lease_held():
        metadata = await _metadata_strays_switch(app_container, logger)
        try:
            with system("stored_retention_strays"):
                _stored_stray_cursor, strays = await sweep.run_strays(
                    _stored_stray_cursor, still_leader=lease_held, metadata=metadata,
                )
            total.add(strays)
        except Exception as exc:
            logger.warning("Stored-record stray pass skipped this tick: %s: %s", type(exc).__name__, exc)
    if total.paused:
        logger.warning(
            "Stored-record retention paused: an indexing member does not follow the stored-write protocol, "
            "or the membership check is not available",
            extra={"reason": verdict.reason, "untagged": ", ".join(verdict.untagged) or None},
        )
    if total.purged or total.strays_purged or total.metadata_strays_purged or total.failed:
        logger.info(
            "Stored-record retention: %d replaced document(s), %d stray(s) and %d replaced metadata document(s) "
            "purged, %d marked, %d held for want of a retire route, %d mapping(s) left for a recent older-writer "
            "write, %d failure(s), of %d scanned",
            total.purged, total.strays_purged, total.metadata_strays_purged, total.marked, total.held_no_fence,
            total.fingerprints, total.failed, total.scanned,
        )
    if total.metadata_strays_would_purge:
        logger.info(
            "Stored-record stray pass (dry run): would purge %d replaced metadata document(s)",
            total.metadata_strays_would_purge,
        )
    return total.purged + total.strays_purged + total.metadata_strays_purged


async def _metadata_strays_switch(app_container: IndexingAppContainer, logger: logging.Logger) -> "TaskSettings | None":
    """The ``metadataStrays`` switch from ``dataRetention``; None (metadata documents left alone) when unreadable."""
    from app.edition_services import janitor_settings_config
    from app.modules.artifacts.stored_retention import METADATA_STRAYS_TASK
    from app.services.janitor.settings import load_retention_settings

    try:
        settings = await load_retention_settings(await janitor_settings_config(app_container))
    except Exception as exc:
        logger.warning("Stored-record stray pass leaves metadata documents alone: settings unreadable: %s", error_text(exc))
        return None
    return settings.task(METADATA_STRAYS_TASK, default_enabled=True, default_dry_run=True)


async def _sweep_orphaned_virtual_record_mappings(
    *,
    graph_provider: IGraphDBProvider,
    pipeline: "IndexingPipeline",
    logger: logging.Logger,
    page_size: int,
    org_id: str,
) -> int:
    """Clean up VRIDs whose vectors outlived every graph record referencing them.

    An abandoned VRID can be stranded: on an N:1 split the record is repointed at
    a fresh VRID *before* the old one is cleaned up, so if that cleanup fails the
    old VRID has no record left to find it by — and the membership backfill walks
    records, not VRIDs, so it can never reach it either.

    virtualRecordToDocIdMapping is the durable marker for this. It is written per
    VRID and removed only by a successful cleanup, so a mapping whose VRID has no
    records is exactly an orphan. Reusing rewrite_or_delete_virtual_record keeps
    the confirming re-read, so a lagging graph read cannot delete live vectors.

    Orphans are rare but the mapping collection is large, and each page costs a
    graph read, so a full scan per tick would be standing work for almost no
    yield. Instead each tick walks a bounded slice and leaves the cursor where it
    stopped, wrapping at the end: the collection is covered over many ticks
    rather than all at once. The cursor is per-process and resets on restart —
    acceptable, since nothing here is required to be timely.
    """
    from app.modules.transformers.vectorstore import VirtualRecordBusy

    swept = 0
    after_key = _orphan_sweep_cursor.get(org_id, "")
    pages_scanned = 0
    now = time.monotonic()
    for key in [k for k, until in _orphan_kept_until.items() if until <= now]:
        del _orphan_kept_until[key]
    pacer = LoopShare(max_pause_seconds=ORPHAN_SCAN_MAX_PAUSE_SECONDS)
    while pages_scanned < ORPHAN_SCAN_MAX_PAGES_PER_TICK:
        pages_scanned += 1
        try:
            page = await graph_provider.get_virtual_record_mappings_page(org_id, after_key, page_size)
        except GraphIndexNotReady:
            platform_events.emit("recovery.index_not_ready.skipped", sweep="orphan_mappings")
            break           # skipped for this pass (the provider said so, once); the cursor stays
        except Exception as exc:
            # A page that could not be read is not the end of the collection: the cursor stays where it was, and the next tick reads it again.
            logger.warning("Could not read a page of the virtual record mappings of the organisation: %s", type(exc).__name__)
            break
        if not page:
            after_key = ""  # ran off the end; restart from the top next tick
            break

        vrids = [
            vrid
            for mapping in page
            if isinstance(vrid := mapping.get("_key") or mapping.get("id"), str) and vrid
        ]
        # The org a mapping row names is the one its points are cleaned up for.
        org_of = {
            vrid: mapping.get("orgId")
            for mapping in page
            if isinstance(vrid := mapping.get("_key") or mapping.get("id"), str) and vrid
        }
        # A copy a record just left (its replacement committed) is kept for the grace: a reader's cached map may still name it.
        retired_at = {
            vrid: mapping.get(keep_old_copy.RETIRED_AT_FIELD)
            for mapping in page
            if isinstance(vrid := mapping.get("_key") or mapping.get("id"), str) and vrid
        }
        try:
            # One read per page, not one per mapping: the answer is the same,
            # and on Neo4j each read is a millisecond of the indexing loop.
            # Raising, not answering empty: an empty answer would read as "no
            # records reference these" and clean them all up.
            in_use = await graph_provider.get_virtual_record_ids_in_use(vrids)
            unreferenced = [vrid for vrid in vrids if vrid not in in_use]
            # Content still held by a record in the trash is the purge's to
            # remove; releasing it here would delete a restorable record's
            # stored content ahead of time.
            trashed = (
                await graph_provider.get_virtual_record_ids_in_use(
                    unreferenced, visibility=RecordVisibility.DELETED
                )
                if unreferenced
                else set()
            )
        except Exception as exc:
            logger.warning(
                "Could not check %d virtual record(s) for orphaned vectors: %s",
                len(vrids),
                error_text(exc),
            )
            unreferenced, trashed = [], set()
        for vrid in unreferenced:
            if vrid in trashed:
                continue
            if not org_of.get(vrid):
                continue      # a row that names no organisation is the unscoped pass's (_clean_mappings_without_org)
            if (org_of[vrid], vrid) in _orphan_kept_until:
                continue
            # A copy may have been retired (or retired again) after this page was read, whatever mark the page shows: the mark is read
            # again right before the delete, and a read that fails leaves the copy for the next pass.
            try:
                row = await graph_provider.get_document(vrid, CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value, raise_on_error=True)
            except Exception:
                continue
            retired = (row or {}).get(keep_old_copy.RETIRED_AT_FIELD, retired_at.get(vrid))
            if isinstance(retired, (int, float)) and time.time() * 1000 - retired < keep_old_copy.grace_seconds() * 1000:
                continue
            try:
                with for_org(org_of[vrid], job="orphan-sweep"):
                    outcome = await pipeline.rewrite_or_delete_vector_membership(vrid)
            except VirtualRecordBusy:
                logger.debug("Orphaned virtual record %s is held by another task; next pass", vrid)
                continue
            except Exception as exc:
                logger.error(
                    "Failed to clean up orphaned vectors for virtual record %s: %s",
                    vrid,
                    error_text(exc),
                )
                continue
            if outcome == "deleted":
                swept += 1
            elif outcome == "kept":
                _orphan_kept_until[(org_of[vrid], vrid)] = time.monotonic() + ORPHAN_KEPT_RECHECK_SECONDS
        await pacer.pause()

        if len(page) < page_size:
            after_key = ""
            break
        after_key = str(page[-1].get("_key") or page[-1].get("id") or "")
        if not after_key:
            break

    _orphan_sweep_cursor[org_id] = after_key

    if swept:
        logger.info(
            "Cleaned up %d orphaned virtual record(s) whose vectors outlived "
            "every referencing record",
            swept,
        )
    return swept



async def _repair_records_without_points(
    *,
    app_container: IndexingAppContainer,
    graph_provider: IGraphDBProvider,
    pipeline: "IndexingPipeline",
    producer: "IMessagingProducer",
    run_coordination: Callable[[Awaitable[Any]], Awaitable[Any]],
    org_ids: list[str],
    deleted_orgs: set[str],
    logger: logging.Logger,
) -> int:
    """Re-index, per organisation and within its budget, the COMPLETED records whose virtual record lost its points (see
    ``points_repair``). The organisations this pass listed as deleted are skipped without a read. Returns how many were
    re-queued."""
    settings = RepairSettings.from_env()
    if settings.mode == REPAIR_MODE_OFF:
        return 0
    config_service = app_container.config_service()

    async def publish(topic: str, event: dict[str, Any]) -> object:
        payload = event["payload"]
        return await run_coordination(producer.send_event(
            topic=topic, event_type=event["eventType"], payload=payload, key=str(payload.get("recordId") or ""),
        ))

    rebuilding: bool | None = None

    async def rebuild_running() -> bool:
        # Once per pass, and only once an org is due: each check builds a TLS cluster client that holds megabytes until the
        # garbage collector frees it, and one per org exhausted the indexing service's memory on an install with thousands.
        nonlocal rebuilding
        if rebuilding is None:
            rebuilding = await vector_rebuild_running(config_service)
        return rebuilding

    requeued = 0
    for org_id in org_ids:
        if org_id in deleted_orgs:
            continue
        try:
            with for_org(org_id, job="points_repair"):
                result = await repair_completed_without_points(
                    org_id=org_id,
                    graph_provider=graph_provider,
                    pipeline=pipeline,
                    publish=publish,
                    config_service=config_service,
                    logger=logger,
                    settings=settings,
                    rebuild_running=rebuild_running,
                )
            requeued += result.requeued if result is not None else 0
        except Exception as exc:
            _org_pass_failed(logger, "points_repair", org_id, exc)
    return requeued


_unscoped_mapping_cursor = ""      # the key the unscoped walk stopped after ("" = from the top)


async def _clean_mappings_without_org(
    *, graph_provider: IGraphDBProvider, pipeline: "IndexingPipeline", logger: logging.Logger, page_size: int,
) -> int:
    """Clean up the orphan mappings that name no organisation: each owning organisation's points of that virtual record, then the row.

    The per-organisation scan filters on ``orgId``, so a mapping an older bare upsert wrote without one is never listed under any
    organisation. It is found here, by a bounded unscoped slice (a store that keeps every row under an organisation refuses an unscoped
    read: it has no such rows). The points name their owners; the cleanup runs under each owner for that one virtual record only, and the
    row goes with the last of them, or at once when no points are left. Rows marked ``orgNotResolved`` by the vector org-resolution sweep
    are that sweep's. Returns how many were cleaned up.
    """
    global _unscoped_mapping_cursor  # noqa: PLW0603 - per process, like the per-organisation cursors
    from app.modules.transformers.vectorstore import VirtualRecordBusy

    swept, after_key = 0, _unscoped_mapping_cursor
    try:
        for _ in range(ORPHAN_SCAN_MAX_PAGES_PER_TICK):
            with system("orphan_mapping_unscoped"):
                page = await graph_provider.get_virtual_record_mappings_page(None, after_key, page_size)
                if not page:
                    after_key = ""
                    break
                bare = [
                    str(d.get("_key") or d.get("id")) for d in page
                    if (d.get("_key") or d.get("id")) and not d.get("orgId") and not d.get("orgNotResolved")
                ]
                in_use = await graph_provider.get_virtual_record_ids_in_use(bare) if bare else set()
                unreferenced = [v for v in bare if v not in in_use]
                # Content still held by a record in the trash is the purge's to remove.
                trashed = await graph_provider.get_virtual_record_ids_in_use(unreferenced, visibility=RecordVisibility.DELETED) if unreferenced else set()
            for vrid in unreferenced:
                if vrid in trashed:
                    continue
                try:
                    with system("orphan_mapping_unscoped"):
                        owners = await pipeline.orgs_holding_points(vrid)
                        if not owners and await pipeline.release_orphan_mapping(vrid):
                            swept += 1
                    outcome = None
                    for owner in sorted(owners):
                        with for_org(owner, job="orphan-sweep"):
                            outcome = await pipeline.rewrite_or_delete_vector_membership(vrid)
                except VirtualRecordBusy:
                    logger.debug("Org-less mapping %s is held by another task; next pass", vrid)
                    continue
                except Exception as exc:      # the rest of the page is still cleaned; this one is tried again next pass
                    logger.error("Failed to clean up the orphaned vectors of org-less mapping %s: %s", vrid, error_text(exc))
                    continue
                if outcome == "deleted":
                    swept += 1
            if len(page) < page_size:
                after_key = ""
                break
            after_key = str(page[-1].get("_key") or page[-1].get("id") or "")
            if not after_key:
                break
    except SystemContextNotAllowed:
        return swept      # the store keeps every row under an organisation: there is nothing without one
    except Exception as exc:
        logger.warning("Could not look for mappings without an organisation this pass: %s: %s", type(exc).__name__, exc)
    _unscoped_mapping_cursor = after_key
    return swept


async def _sweep_queued_records_for_inactive_connectors(
    *,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    page_size: int,
    org_id: str,
    unowned_connectors: Sequence[str] = (),
    owned_connectors: Sequence[str] | None = None,
) -> int:
    """Move stranded records on inactive connectors to AUTO_INDEX_OFF.

    Disabling a connector sweeps its backlog at the time of the toggle, but that
    cannot help rows queued during the toggle, a sweep that failed part-way, or a
    connector disabled before that sweep existed. This is the self-healing path
    for all three.

    Never re-publishes. A row on a *live* connector is left alone: its message may
    still be sitting in the broker, and re-queuing would duplicate the work.

    QUEUED rows are unreachable by the main stale scan — it filters on
    IN_PROGRESS, and a QUEUED row has no processingStartedAt to age out — so
    without this they sit for ever.

    IN_PROGRESS rows are included past a short grace period. The main scan waits
    for `is_stale`'s cutoff — one lease interval with a concurrency manager,
    else stale_recovery_after_seconds (~182 min) — which is right for a
    pipeline that might still finish and wrong here: the connector has already
    been popped from connectors_map, so nothing in flight can succeed. One lease
    interval is enough to be sure no worker still owns the row.

    The connectors come first: a handful of app documents, of which the
    inactive ones are the only place a row can be stranded. With none, the pass
    reads no record at all. A connector with rows to move is walked one status
    at a time by key (a seek of its (connector, status, key) index), so a page
    costs a page however many records wait on the live connectors, and rows
    that leave the status as they are moved shift nothing. Records of a
    connector that has no app document are not visited: deleting a connector
    deletes its records.
    """
    swept = 0
    # None means "could not read this pass" -- recorded so the lookup is not
    # repeated, but never mistaken for "inactive". Rebuilt on the next tick.
    connector_active: dict[str, bool | None] = {}
    in_progress_cutoff_ms = get_epoch_timestamp_in_ms() - int(
        messaging_env.concurrency_lease_seconds * 1000
    )

    async def _is_inactive(connector_id: str) -> bool:
        if connector_id not in connector_active:
            try:
                # `raise_on_error`, because saying yes here parks the record as
                # AUTO_INDEX_OFF. Without it an unreadable graph answers None,
                # which is the same answer a deleted connector gives -- so a
                # restart would take healthy records out of indexing for good,
                # under a status that reads as somebody's deliberate setting.
                instance = await graph_provider.get_document(
                    connector_id, CollectionNames.APPS.value, raise_on_error=True
                )
            except Exception as e:
                # Remembered as unreadable for the rest of this pass, not
                # retried: on Neo4j a restart surfaces only after the 30s
                # connection-acquisition timeout, so asking again would hold
                # recovery for the best part of an hour while hammering the
                # database trying to come back.
                logger.warning(
                    "Could not read connector %s, so leaving its records alone "
                    "this pass rather than parking them: %s", connector_id, error_text(e)
                )
                connector_active[connector_id] = None
            else:
                # A listed connector whose document is gone counts as inactive:
                # its records can never be indexed again.
                connector_active[connector_id] = bool(
                    instance and instance.get("isActive", False)
                )
        # Unreadable is not inactive, so nothing is parked on a failed read.
        return connector_active[connector_id] is False

    # A failed listing raises: an incomplete list is not a shorter one.
    connector_ids = sorted({*(owned_connectors if owned_connectors is not None else await org_connector_ids(graph_provider, org_id, page_size)), *unowned_connectors})
    inactive = [connector_id for connector_id in connector_ids if await _is_inactive(connector_id)]
    if not inactive:
        return 0

    async def _pages(connector_id: str, status_value: str) -> AsyncGenerator[list[dict], None]:
        if status_value == ProgressStatus.QUEUED.value:
            # The page the stranded-record sweep reads: a seek of (connector, status, key) that stops at the limit. The unowned connectors are
            # shared by the orgs, so a walk of one reads only this org's rows of it.
            async for page in _waiting_record_pages(
                graph_provider, logger, org_id=org_id, connector_id=connector_id, status=status_value, page_size=page_size,
                count_foreign=connector_id not in unowned_set, walk=_WaitingWalk(), sweep="inactive_connector",
            ):
                yield page
            return
        # IN_PROGRESS is the rows being worked on: a handful per connector, which the keyset read of the generic page (a sort of the connector's
        # rows of this status per page, on Neo4j) is cheap for. "" rather than None, so the first page has the key predicate too: Neo4j uses a
        # composite index only when every property in it has one.
        after_key = ""
        while True:
            try:
                page = await graph_provider.get_documents_paginated(
                    CollectionNames.RECORDS.value,
                    limit=page_size,
                    filters={"connectorId": connector_id, "indexingStatus": status_value, "orgId": org_id},
                    sort_field="_key",
                    raise_on_error=True,
                    after_key=after_key,
                )
            except Exception as exc:
                # Not an empty page: the rest of this walk waits for the next pass.
                logger.warning(
                    "Could not read the %s records of inactive connector %s; leaving them for the next pass: %s",
                    status_value, connector_id, type(exc).__name__,
                )
                return
            if not page:
                return
            yield page
            after_key = page[-1].get("_key") or page[-1].get("id") or ""
            if len(page) < page_size or not after_key:
                return

    unowned_set = frozenset(unowned_connectors)
    for connector_id in inactive:
        for status_value in (
            ProgressStatus.QUEUED.value,
            ProgressStatus.IN_PROGRESS.value,
        ):
            async for page in _pages(connector_id, status_value):
                for record in page:
                    if record.get("origin") != OriginTypes.CONNECTOR.value:
                        continue

                    if status_value == ProgressStatus.IN_PROGRESS.value:
                        started_at = record.get("processingStartedAt")
                        try:
                            recently_started = (
                                started_at is not None
                                and float(started_at) > in_progress_cutoff_ms
                            )
                        except (TypeError, ValueError):
                            recently_started = False
                        if recently_started:
                            continue

                    record_key = record.get("_key") or record.get("id")
                    if not record_key:
                        continue
                    try:
                        await graph_provider.update_node(
                            record_key,
                            CollectionNames.RECORDS.value,
                            {
                                "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
                                "processingStartedAt": None,
                                "reason": CONNECTOR_OFF,
                            },
                        )
                        swept += 1
                    except Exception as exc:
                        logger.error(
                            "Failed to move record %s to manual indexing: %s",
                            record_key,
                            error_text(exc),
                        )

    if swept:
        logger.info(
            "Moved %d record(s) on inactive connectors to manual indexing", swept
        )
    return swept


# After each re-send of the same record the wait before the next one doubles,
# up to this (or the configured minimum age, if that is longer).
STRANDED_REPUBLISH_BACKOFF_CAP_SECONDS = 24 * 3600.0
# How far a record's queue time and the broker's timestamp for its event may
# disagree: the two are stamped by different hosts, and the record is stamped
# before its event is sent.
STRANDED_QUEUE_CLOCK_ALLOWANCE_MS = 5 * 60 * 1000


def _handoff_still_needed(
    handoff_lost: Callable[[Mapping[str, Any]], Awaitable[bool]] | None, scanned: Mapping[str, Any]
) -> Callable[[Mapping[str, Any]], Awaitable[bool]]:
    """Read again under the record's lease: nobody sent it since the scan (its claim is as the scan saw it) and its hand-off is
    still lost. Of several sweeps that scanned the same record, the first to hold the lease sends it and the rest find its claim."""
    async def check(fresh: Mapping[str, Any]) -> bool:
        if fresh.get("lastRepublishedAt") != scanned.get("lastRepublishedAt") or fresh.get("republishCount") != scanned.get("republishCount"):
            return False
        if handoff_lost is None:
            return False
        try:
            return await handoff_lost(fresh)
        except Exception:  # not read: not sent (the next walk asks again)
            return False

    return check


#: The walk name of the indexed records whose stage hand-off may be lost.
_HANDOFF_WALK = "HANDOFF_PENDING"
#: The share of one recovery interval the lost-hand-off walk may spend (page reads, stage-state reads and sends together); what a pass
#: reads follows from how fast the stores answer, measured as it goes.
HANDOFF_WALK_SHARE = 0.25


@dataclass
class _HandoffWalk:
    """One organisation's place in the lost-hand-off walk, and when its last cycle ended (epoch ms)."""

    kind: int = 0
    after_key: str | None = None
    finished_at: float | None = None

    def to_json(self) -> dict[str, Any]:
        return {"kind": self.kind, "afterKey": self.after_key, "finishedAt": self.finished_at}

    @classmethod
    def from_json(cls, value: object) -> "_HandoffWalk":
        if not isinstance(value, dict):
            return cls()
        kind, after_key, finished = value.get("kind"), value.get("afterKey"), value.get("finishedAt")
        return cls(
            kind=kind if isinstance(kind, int) and not isinstance(kind, bool) and 0 <= kind <= len(EXTRACTION_WAITING_KINDS) else 0,
            after_key=after_key if isinstance(after_key, str) else None,
            finished_at=float(finished) if isinstance(finished, (int, float)) and not isinstance(finished, bool) else None,
        )


class HandoffWalkStore(Protocol):
    """Where the walk's place is kept: one place for the whole cluster (the pass runs under the cluster-wide recovery lease, so one
    pod reads and writes it at a time), so a pod that takes the lease next goes on from where the last one stopped."""

    async def load(self, org_id: str) -> _HandoffWalk: ...

    async def save(self, org_id: str, walk: _HandoffWalk) -> None: ...


#: The clock the walk's budget is measured on (a test replaces it).
_walk_clock: Callable[[], float] = time.monotonic

#: The in-process fallback and the default of tests: a process-local dict.
_handoff_walks: dict[str, _HandoffWalk] = {}


class _MemoryWalkStore:
    """Keeps the places in ``places`` (the module's dict by default)."""

    def __init__(self, places: dict[str, _HandoffWalk] | None = None) -> None:
        self._places = _handoff_walks if places is None else places

    async def load(self, org_id: str) -> _HandoffWalk:
        # A copy, as a store that serialises gives: a place the pass does not save is not kept.
        return replace(self._places.get(org_id, _HandoffWalk()))

    async def save(self, org_id: str, walk: _HandoffWalk) -> None:
        self._places[org_id] = replace(walk)


class ConfigWalkStore(ConfigPlaceStoreBase[_HandoffWalk]):
    """The walk's place in the cluster's key-value store (``KV_STORE_TYPE``: Redis, etcd or PostgreSQL), where the pods' coordination state lives."""

    # Under ``state:``: the key-value access matrix lets the indexing service read and write that prefix (its coordination state), and no other
    # it could use here without a migration of the matrix.
    PREFIX = "state:indexing:lost_handoff_walk:"
    WHAT = "lost-hand-off walk"

    def _empty(self) -> _HandoffWalk:
        return _HandoffWalk()

    def _read(self, raw: object) -> _HandoffWalk:
        return _HandoffWalk.from_json(raw)

    def _write(self, place: _HandoffWalk) -> object:
        return place.to_json()


def _republishes_since_queued(record: dict[str, Any], enabled_at: object = None) -> int:
    """How many times the sweep has re-sent this record since it was last put in line.

    ``enabled_at`` is when the connector of a record parked while it was off
    was turned on again, which puts the record in line again without moving
    its queuedAtTimestamp.
    """
    if not _is_clock(record.get("lastRepublishedAt")):
        return 0
    last_republished_at = float(record["lastRepublishedAt"])
    for put_in_line_at in (record.get("queuedAtTimestamp"), enabled_at):
        if _is_clock(put_in_line_at) and float(put_in_line_at) > last_republished_at:
            # Put in line again since: an earlier wait's re-sends say
            # nothing about this one.
            return 0
    try:
        count = int(record.get("republishCount") or 0)
    except (TypeError, ValueError):
        count = 0
    # A row re-sent before the counter existed has still been re-sent once.
    return max(1, count)


def _is_clock(value: object) -> bool:
    """Whether a stored timestamp can be read as epoch milliseconds: not "inf" or "nan", which parse but order nothing."""
    try:
        return math.isfinite(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return False


def _republish_wait_ms(after_seconds: float, republishes: int) -> float:
    cap = max(after_seconds, STRANDED_REPUBLISH_BACKOFF_CAP_SECONDS)
    # The exponent is clamped only so a corrupt counter cannot overflow.
    return min(after_seconds * 2 ** min(republishes, 32), cap) * 1000


def _intent_resend_wait_ms(record: dict[str, Any], after_seconds: float) -> float:
    """How long after its last touch a record's Force reindex request waits before it is sent again.

    The first send comes ``after_seconds`` after the request (or its hand-over); each re-send doubles the wait, up to
    the stranded sweep's cap. Counted from the intent's own writes, which reset ``republishCount``, so a record that
    waited long before the request does not inherit that wait.
    """
    at = record.get(refresh_intent.AT_FIELD)
    last = record.get("lastRepublishedAt")
    sent_since = _is_clock(last) and _is_clock(at) and float(last) >= float(at)
    n = 0
    if sent_since:
        try:
            n = max(1, int(record.get("republishCount") or 0))
        except (TypeError, ValueError):
            n = 1
    return _republish_wait_ms(after_seconds, n)


async def _republish_refresh_intents(
    *,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    producer: "IMessagingProducer",
    run_coordination: CoordinationRunner,
    concurrency_manager: DistributedConcurrencyManager | None,
    page_size: int,
    org_id: str,
    read_backlog: Callable[[], Awaitable[LaneBacklog]] | None = None,
) -> int:
    """Send again the Force reindex requests whose event was lost, whatever status their record is in.

    A request is stored on the record when it is made (``modules/indexing/refresh_intent.py``). The event that
    carries it can be lost (dropped, a hand-back that never came back, a publish that failed), and a plain event or
    a twin's completion can write the record's final status before it is served; the status says nothing, so this
    selects on the field. A record is left alone while its lease is held, while a rate-limit wait is on, and while
    the queue still holds work older than it. The wait before the first send and between sends is the stranded
    sweep's, counted from the request. An intent older than its life is cleared, counted and, on a row that is not
    COMPLETED, explained in the record's reason.
    """
    after_seconds = messaging_env.stranded_record_republish_after_seconds
    if after_seconds <= 0:
        return 0
    pass_started_ms = get_epoch_timestamp_in_ms()
    backlog: LaneBacklog | None = None
    backlog_read = False
    sent = 0
    after_key: str | None = None

    async def _lanes() -> LaneBacklog | None:
        nonlocal backlog, backlog_read
        if not backlog_read:
            backlog_read = True
            if read_backlog is not None:
                try:
                    backlog = await read_backlog()
                except Exception as e:
                    logger.warning("Could not read the indexing queue's backlog for the refresh sweep: %s: %s", type(e).__name__, e)
        return backlog

    @contextlib.asynccontextmanager
    async def _record_lease(key: str) -> AsyncGenerator[bool, None]:
        """The per-record lease every change this sweep makes to a request is made under; False when someone holds it."""
        owner = f"refresh-intent:{uuid4().hex}"
        pool = f"record:{key}"
        held = False
        try:
            if concurrency_manager is None:
                yield True
                return
            held = await concurrency_manager.try_acquire(pool, owner, 1, messaging_env.concurrency_lease_seconds)
            yield held
        finally:
            if held and concurrency_manager is not None:
                try:
                    await concurrency_manager.release(pool, owner)
                except Exception as release_exc:
                    logger.warning("Failed to release the refresh-sweep lease for %s: %s", key, error_text(release_exc))

    def _due(row: dict[str, Any], now_ms: int) -> bool:
        """Whether the request on ``row`` has waited long enough for its next send (the sweep's wait, from the request's own writes)."""
        touched = max(_clock_or(row.get(refresh_intent.AT_FIELD), 0), _clock_or(row.get("lastRepublishedAt"), 0))
        return now_ms - touched >= _intent_resend_wait_ms(row, after_seconds)

    async def _fresh(key: str) -> dict[str, Any] | None:
        return await graph_provider.get_document(key, CollectionNames.RECORDS.value, raise_on_error=True)

    async def _expire(record: dict[str, Any], key: str) -> None:
        held = refresh_intent.stored_intent(record)
        if held is None:
            return
        try:
            async with _record_lease(key) as leased:
                if not leased:
                    return
                # Decided on the row as it is now, under the lease: a hand-over or a new request since the scan has moved the time
                # or the id, and a run that holds the record (or still enriches it) does not age out under it.
                fresh = await _fresh(key)
                now_ms = get_epoch_timestamp_in_ms()
                if (
                    fresh is None or refresh_intent.stored_intent(fresh) is None or refresh_intent.stored_intent(fresh)[0] != held[0]  # type: ignore[index]
                    or not refresh_intent.expired_intent(fresh, now_ms)
                    or ProgressStatus.IN_PROGRESS.value in (fresh.get("indexingStatus"), fresh.get("extractionStatus"))
                ):
                    return
                if refresh_intent.served(fresh):
                    # Already served (a clear that did not land): it is not an expiry, so no count, no log of a refresh that never ran,
                    # and no reason written.
                    await refresh_intent.clear_intent(
                        graph_provider, key, held[0], expected_at=(refresh_intent.stored_intent(fresh) or (0, None))[1],
                    )
                    return
                updates: dict[str, Any] = {}
                if fresh.get("indexingStatus") != ProgressStatus.COMPLETED.value and fresh.get("reason") != CONNECTOR_OFF:
                    # Not over CONNECTOR_OFF: the stranded scan finds a row parked while its connector was off by that reason.
                    updates["reason"] = refresh_intent.REFRESH_EXPIRED_REASON
                if await refresh_intent.clear_intent(
                    graph_provider, key, held[0], updates, expected_at=(refresh_intent.stored_intent(fresh) or (0, None))[1],
                ):
                    platform_events.emit("record.refresh_intent.changed", change="expired")
                    logger.warning(
                        "The Force reindex requested for record %s was not served within its life and is dropped (record status %s)",
                        key, fresh.get("indexingStatus"),
                    )
        except Exception as exc:
            logger.error("Failed to expire the Force reindex of record %s: %s", key, error_text(exc))

    connector_state: dict[str, bool | None] = {}

    async def _read_connector(connector_id: str) -> bool | None:
        try:
            app = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        except Exception as exc:
            logger.warning("Could not read connector %s for the refresh sweep; leaving its requests for the next pass: %s", connector_id, error_text(exc))
            return None
        if await work_held(org_id, connector_id, models=True):
            return None  # its events wait in the queue: left for a pass after the hold
        return bool(app and app.get("isActive", False) and app.get("status") != APP_STATUS_DELETING)

    async def _connector_can_run(record: dict[str, Any]) -> bool | None:
        """True when the record's connector is on, False when it is off, removed or being deleted, None when it could not be
        read (the record is left for the next pass). A cached answer for this pass: advisory only, a clear reads it again."""
        connector_id = record.get("connectorId")
        if not connector_id or record.get("origin") != OriginTypes.CONNECTOR.value:
            return True
        cid = str(connector_id)
        if cid not in connector_state:
            connector_state[cid] = await _read_connector(cid)
        return connector_state[cid]

    async def _end_for_connector(record: dict[str, Any], key: str, intent_id: str) -> None:
        """Ends a request whose connector looked off: confirmed under the lease, on the row and the connector as they are now."""
        try:
            async with _record_lease(key) as leased:
                if not leased:
                    return
                fresh = await _fresh(key)
                if fresh is None or refresh_intent.live_intent(fresh, get_epoch_timestamp_in_ms()) != intent_id:
                    return
                connector_id = str(fresh.get("connectorId") or "")       # the row's connector now, not the scanned row's
                if not connector_id or await _read_connector(connector_id) is not False:
                    connector_state.pop(connector_id, None)                   # it came back, or could not be read: keep the request
                    return
                if await refresh_intent.clear_intent(
                    graph_provider, key, intent_id, expected_at=(refresh_intent.stored_intent(fresh) or (0, None))[1],
                ):
                    platform_events.emit("record.refresh_intent.changed", change="connector_off")
                    logger.info("The Force reindex of record %s ended: its connector is off or removed", key)
        except Exception as exc:
            logger.error("Failed to end the Force reindex of record %s for its connector: %s", key, error_text(exc))

    async def _end_served(record: dict[str, Any], key: str, intent_id: str) -> None:
        try:
            async with _record_lease(key) as leased:
                if not leased:
                    return
                fresh = await _fresh(key)
                if fresh is not None and refresh_intent.live_intent(fresh, get_epoch_timestamp_in_ms()) == intent_id and refresh_intent.served(fresh):
                    await refresh_intent.clear_intent(
                        graph_provider, key, intent_id, expected_at=(refresh_intent.stored_intent(fresh) or (0, None))[1],
                    )
        except Exception as exc:
            logger.error("Failed to end the served Force reindex of record %s: %s", key, error_text(exc))

    async def _send(record: dict[str, Any], key: str, intent_id: str) -> bool:
        try:
            async with _record_lease(key) as leased:
                if not leased:
                    return False
                # The snapshot may be old: read the record again under the lease, and send only the request it still holds, and
                # only if it is due on the row as it is now (a hand-over or another sender since the scan has moved its clocks).
                fresh = await _fresh(key)
                now_ms = get_epoch_timestamp_in_ms()
                if (
                    fresh is None or not is_live_record(fresh) or is_deferred_until_later(fresh, now_ms)
                    or refresh_intent.live_intent(fresh, now_ms) != intent_id or not _due(fresh, now_ms)
                ):
                    return False
                # The connector of the row as it is now, read here and not taken from the pass's cache: a connector turned off since
                # must not get a claim and an enqueue that the delivery guard cannot take back. Unreadable counts as not eligible.
                if (
                    fresh.get("origin") == OriginTypes.CONNECTOR.value and fresh.get("connectorId")
                    and await _read_connector(str(fresh["connectorId"])) is not True
                ):
                    return False
                republishes = int(fresh.get("republishCount") or 0) if _is_clock(fresh.get("lastRepublishedAt")) else 0
                # Claimed before the send, and only if nobody changed the request or claimed since the read (a compare-and-set on the
                # id, the request's time and the last send).
                claim_expected = {
                    refresh_intent.ID_FIELD: intent_id, refresh_intent.AT_FIELD: fresh.get(refresh_intent.AT_FIELD),
                    "lastRepublishedAt": fresh.get("lastRepublishedAt"),
                }
                claim = {"lastRepublishedAt": now_ms, "republishCount": republishes + 1}
                if not await graph_provider.update_node_fields_if_match(key, CollectionNames.RECORDS.value, claim, claim_expected):
                    return False
                event_type, payload = record_event(
                    fresh, record_key=key, connector_id=str(fresh.get("connectorId") or ""), restored_upload=False,
                )
                try:
                    await run_coordination(
                        producer.send_event(topic=Topic.RECORD_EVENTS.value, event_type=event_type, payload=payload, key=str(key))
                    )
                except BaseException:
                    # Any end of the send that is not an acceptance (a failure, or a shutdown that cancels the sweep): the claim is put
                    # back, conditionally, so the next pass does not wait out a backoff for a send that did not happen; a cancellation is
                    # re-raised. The request keeps its id on any later send, so a delivery whose acceptance was uncertain is deduplicated.
                    with contextlib.suppress(Exception):
                        await asyncio.shield(graph_provider.update_node_fields_if_match(
                            key, CollectionNames.RECORDS.value,
                            {"lastRepublishedAt": fresh.get("lastRepublishedAt"), "republishCount": fresh.get("republishCount")},
                            {refresh_intent.ID_FIELD: intent_id, "lastRepublishedAt": now_ms},
                        ))
                    raise
                platform_events.emit("record.refresh_intent.changed", change="resent")
                return True
        except Exception as exc:
            logger.error("Failed to re-send the Force reindex of record %s: %s", key, error_text(exc))
            return False

    while True:
        page = await graph_provider.get_records_with_refresh_intent(org_id, after_key=after_key, limit=page_size)
        if not page:
            break
        after_key = str(page[-1].get("_key") or page[-1].get("id") or "") or None
        for record in page:
            key = record.get("_key") or record.get("id")
            if not key:
                continue
            if refresh_intent.expired_intent(record, pass_started_ms):
                if record.get("indexingStatus") != ProgressStatus.IN_PROGRESS.value:
                    await _expire(record, str(key))          # a record a run holds does not age out under it: its end serves it
                continue
            intent_id = refresh_intent.live_intent(record, pass_started_ms)
            if intent_id is None or is_deferred_until_later(record, pass_started_ms):
                continue
            if refresh_intent.served(record):
                # A refresh of a request at least this new has run on the record (a leftover of a clear that did not land): it is not
                # sent again; it is cleared under the lease.
                await _end_served(record, str(key), intent_id)
                continue
            if not _due(record, pass_started_ms):
                continue
            can_run = await _connector_can_run(record)
            if can_run is None:
                continue
            if can_run is False:
                # A Force reindex of a record whose connector is off, removed or being deleted cannot run: the request ends
                # here, as it does when stale recovery parks the record, and the record's own state says why it did not. The
                # state is confirmed again where the request is cleared.
                await _end_for_connector(record, str(key), intent_id)
                continue
            lanes = await _lanes()
            if lanes is not None:
                _, preview = record_event(record, record_key=str(key), connector_id=str(record.get("connectorId") or ""))
                oldest = lanes.oldest_waiting_for(preview)
                touched = max(_clock_or(record.get(refresh_intent.AT_FIELD), 0), _clock_or(record.get("lastRepublishedAt"), 0))
                if oldest is not None and oldest <= touched + STRANDED_QUEUE_CLOCK_ALLOWANCE_MS:
                    continue
            if await _send(record, str(key), intent_id):
                sent += 1
        if after_key is None or len(page) < page_size:
            break
    if sent:
        logger.info("Re-sent the Force reindex of %d record(s) whose event was lost", sent)
    return sent


def _clock_or(value: object, default: float) -> float:
    return float(value) if _is_clock(value) else default  # type: ignore[arg-type]


class _WaitingWalk:
    """What a walk of ``_waiting_record_pages`` saw besides its pages."""

    def __init__(self) -> None:
        self.foreign_org_rows = 0       # rows read on the connector that belong to another org than the walk's (counted, never sent)
        self.index_not_ready = False    # the store said the index of the read is missing or populating: the walk was skipped for the pass


async def _waiting_record_pages(
    graph_provider: IGraphDBProvider, logger: logging.Logger, *, org_id: str, connector_id: str, status: str, page_size: int,
    count_foreign: bool, walk: _WaitingWalk, sweep: str = "stranded_waiting",
) -> AsyncGenerator[list[dict], None]:
    """The org's records of ``connector_id`` waiting in ``status`` (QUEUED or NOT_STARTED), in key order after the last key read.

    A page is a seek of one index, so its cost is its own size however many records the store holds, and a record that leaves the status while
    the walk runs shifts nothing (an offset paged walk skipped the next record for each one that left). A page that cannot be read ends this walk,
    said once: it is not an empty page, and nothing is acted on from a page that was not read."""
    after_key: str | None = None
    while True:
        try:
            page = await graph_provider.get_waiting_record_page(org_id, connector_id, status, after_key, page_size, count_foreign=count_foreign)
        except GraphIndexNotReady:
            platform_events.emit("recovery.index_not_ready.skipped", sweep=sweep)
            walk.index_not_ready = True         # the provider said so, once
            return
        except Exception as exc:
            logger.warning(
                "Could not read the %s records of connector %s; leaving them for the next pass: %s", status, connector_id, type(exc).__name__,
            )
            return
        walk.foreign_org_rows += getattr(page, "foreign_org_rows", 0)
        read = getattr(page, "rows_read", len(page))
        if page:
            yield page
        if read < page_size:
            return
        after_key = getattr(page, "last_key", None) or (page[-1].get("_key") or page[-1].get("id") if page else None)
        if not after_key:
            return


async def unowned_connector_ids(
    graph_provider: IGraphDBProvider, org_ids: Sequence[str], page_size: int, owned_by_org: dict[str, list[str]] | None = None,
) -> list[str]:
    """The ids of the connector instances that belong to no organisation: every app document, minus each org's own (``org_connector_ids``).

    A legacy app has no org link and no ``orgId``, yet its records name their org and are swept today (the loop asks the app document, not the org). Skipping
    them would leave those records waiting for ever, so each org's walk also visits these, reading only that org's own records of each. Where every app
    is an org's (PostgreSQL), the answer is empty. A failed read raises: an incomplete list is not a shorter one."""
    owned: set[str] = set()
    for org_id in org_ids:
        with for_org(org_id, job="stranded_republish"):
            ids = await org_connector_ids(graph_provider, org_id, page_size)
        owned.update(ids)
        if owned_by_org is not None:
            owned_by_org[org_id] = ids      # the org's own walk reads these again: the pass lists them once
    every: set[str] = set()
    after_key = ""
    try:
        with system("recovery_apps"):
            while True:
                page = await graph_provider.get_documents_paginated(
                    CollectionNames.APPS.value, limit=max(1, page_size), sort_field="_key", raise_on_error=True, after_key=after_key,
                )
                every.update(str(key) for app in page if (key := app.get("_key") or app.get("id")))
                if len(page) < max(1, page_size) or not (after_key := page[-1].get("_key") or page[-1].get("id")):
                    break
    except SystemContextNotAllowed:
        return []      # a store that refuses the cross-org scan (PostgreSQL) has no app that belongs to no org
    return sorted(every - owned)


async def org_connector_ids(graph_provider: IGraphDBProvider, org_id: str, page_size: int) -> list[str]:
    """The ids of the org's connector instances, in id order: the apps it is linked to and the apps whose own document names it.

    An app linked to the org is its own whatever its document says (one written before documents carried an ``orgId``), and an app whose document
    names the org is its own whatever its links say; an app of neither kind is nobody's to sweep. A failed read raises: an incomplete list is not
    a shorter one, and a sweep that took it for the whole would leave the missing connectors' records waiting for ever."""
    ids: set[str] = set()
    for app in await graph_provider.get_org_apps(org_id, active_only=False, raise_on_error=True) or []:
        if key := app.get("_key") or app.get("id"):
            ids.add(str(key))
    after_key: str | None = None
    while True:
        page = await graph_provider.get_documents_paginated(
            CollectionNames.APPS.value, limit=max(1, page_size), filters={"orgId": org_id}, sort_field="_key",
            raise_on_error=True, after_key=after_key or "",
        )
        ids.update(str(key) for app in page if (key := app.get("_key") or app.get("id")))
        if len(page) < max(1, page_size) or not (after_key := page[-1].get("_key") or page[-1].get("id")):
            break
    return sorted(ids)


# Per organisation: where the waiting-marker backfill is (waiting_backfill.py). A cycle that finishes with nothing to repair, twice in a row, is what lets the
# legacy walk go quiet when the operator has turned it off. The count is a hint, not proof that no replica of an earlier release is writing: a sporadic older writer
# can leave two cycles clean. The operator's precondition (every replica runs a release that keeps the marker) is the gate; turn the walk off only after it; the first cycle after a start always runs, so a restart cannot hide an unmarked record.
_BACKFILL_STATES: dict[str, BackfillState] = {}
_BACKFILL_CLEAN_CYCLES: dict[str, int] = {}


def waiting_backfill_pages_per_pass() -> int:
    try:
        return max(0, int(os.environ.get("STRANDED_WAITING_BACKFILL_PAGES", "5")))
    except ValueError:
        return 5


def stranded_legacy_walk_enabled() -> bool:
    """Whether the stranded-record sweep still walks the whole waiting set of each connector, besides the seeks of the indexes that hold only the records it can
    send. On until the waiting marker and the queue times are backfilled and no replica of an older release is writing (the retirement gate); the seeks run either way."""
    return os.environ.get("STRANDED_SWEEP_LEGACY_WALK", "true").strip().lower() not in ("0", "false", "no", "off")


# The fields of a waiting record a republish claim is made against: the status the scan read it in, its back-off state, and the time it was
# last put back in line (a re-queue stamps that and leaves the others as they were).
_CLAIM_SNAPSHOT_FIELDS = ("indexingStatus", "lastRepublishedAt", "republishCount", "queuedAtTimestamp")


def _parked_while_off_filters(connector_id: str) -> dict[str, str]:
    """The filters of the parked-records walk: the properties of the (connectorId, indexingStatus, reason, key) index and no other, so that on
    Neo4j the keyset's ORDER BY (the filters, then the key) names the index in sequence. Only the turn-off's reason: AUTO_INDEX_OFF from a
    connector's indexing filters has none."""
    return {"connectorId": connector_id, "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, "reason": CONNECTOR_OFF}


async def _repair_unmarked_copies(
    app_container: IndexingAppContainer, graph_provider: IGraphDBProvider, logger: logging.Logger, org_ids: Sequence[str]
) -> None:
    """The owed-copy repair (``modules/pipeline/owed_repair.py``) within its share of the recovery pass (``REPAIR_SHARE``); a failed repair
    does not end the pass. A store whose schema cannot refuse the owed fields has nothing to repair and is not read."""
    from app.modules.pipeline.owed_repair import (
        REPAIR_SHARE,
        ConfigPlaceStore,
        repair_unmarked_copies,
    )
    from app.services.featureflag.platform_settings import named_entities_owed

    if not graph_provider.has_owed_copy_schema_gate():
        return
    places = ConfigPlaceStore(app_container.config_service(), logger)
    entities_owed = await named_entities_owed(app_container.config_service())
    seconds = max(1.0, messaging_env.stale_recovery_interval_seconds) * REPAIR_SHARE
    for org_id in org_ids:
        try:
            with for_org(org_id, job="owed_copy_repair"):
                outcome = await repair_unmarked_copies(
                    graph_provider, org_id, places, entities_owed=entities_owed, now_ms=get_epoch_timestamp_in_ms(), seconds=seconds
                )
            if outcome.marked:
                logger.info("owed_copy_repair org=%s marked=%d scanned=%d done=%s", org_id, outcome.marked, outcome.scanned, outcome.done)
        except Exception as exc:
            _org_pass_failed(logger, "owed_copy_repair", org_id, exc)


async def _republish_stranded_records(
    *,
    graph_provider: IGraphDBProvider,
    logger: logging.Logger,
    producer: "IMessagingProducer",
    run_coordination: CoordinationRunner,
    concurrency_manager: DistributedConcurrencyManager | None,
    page_size: int,
    org_id: str,
    read_backlog: Callable[[], Awaitable[LaneBacklog]] | None = None,
    unowned_connectors: Sequence[str] = (),
    owned_connectors: Sequence[str] | None = None,
    handoff_lost: Callable[[Mapping[str, Any]], Awaitable[bool]] | None = None,
    handoff_walk_store: HandoffWalkStore | None = None,
    handoff_budget_seconds: float | None = None,
    manual_indexing: Callable[[str], Awaitable[bool]] | None = None,
) -> int:
    """Re-publish records that have been waiting on an event that never came.

    The sweep above only rescues rows on connectors that are gone; the main
    stale scan only looks at IN_PROGRESS. A row on a *live* connector whose
    event was lost — dropped by the broker, discarded by a consumer, or never
    published because the send failed after the transaction committed — is
    reachable by neither, so it waits for ever.

    The status cannot say which rows those are: QUEUED is written both by the
    upsert that precedes publishing and by the publish itself. Age alone
    cannot either, because a record queued behind a long backlog is just as
    old as one whose event was lost, and re-sending it lengthens the very
    backlog it is waiting behind. So the broker is asked (``read_backlog``,
    once per pass, and only if some record is old enough to need it): a record
    is left alone while a lane its event could be on still holds work at least
    as old as the record's own queue time, and re-sent once that lane has moved
    past it with the record still waiting.

    STRANDED_RECORD_REPUBLISH_AFTER_SECONDS is the minimum age before a record
    is looked at at all (one hour by default; 0 disables the sweep). After each
    re-send the wait before the next doubles, so a record is never re-sent
    every period for ever -- which is also the whole of the rule on a pass
    where the broker cannot be read.

    Re-publishing is safe to repeat: the handler skips a record that is already
    COMPLETED, and the per-record exclusivity lease stops a republished event
    racing one already in flight.

    Also walked: AUTO_INDEX_OFF with reason CONNECTOR_OFF, parked while its
    connector was off, on a connector that is on again. Turning it on re-queues
    these at once (EntityEventService._requeue_records_parked_while_off); this
    is the net for what that single pass missed -- a refused send, a pass that
    died -- and for a record parked just after it ran. Such a record keeps its
    status here, as the others do, so the same age and back-off bound it, and
    its age also counts from the connector's enabledAtTimestamp, so nothing is
    sent from here while that re-queue may still be sending it. A connector
    with manual indexing on (``manual_indexing``), or whose mode cannot be read,
    is skipped: its records are indexed only when someone asks.

    Also walked (``handoff_lost`` given): INDEXED records (``indexingStatus`` COMPLETED) whose classification is still QUEUED, or
    deferred to first use, and whose revision the stage runtime never recorded: the indexer stopped between the indexed write and
    the hand-off to the stages (``StageIngress.handoff_lost``), and only running the record again dispatches them. Such a record is
    aged from its ``lastIndexTimestamp``, backs off and is gated on its connector exactly as the others, with no count cap, and its
    re-send count restarts when it is indexed again (a send before its indexing says nothing about this wait). The walk is a
    keyset over the organisation's COMPLETED records in each of the two states, made once per ``after_seconds`` per organisation
    (a lost hand-off cannot be younger than that). Copies of such a record only wait: they are settled when its stages end.

    It also ends the wait of a record the handler put back in line because its
    source rate-limited it (``retryNotBefore``, see
    ``modules/indexing/rate_limit_deferral.py``): that record is sent again as
    soon as the time has passed, and not before.
    """
    after_seconds = messaging_env.stranded_record_republish_after_seconds
    if after_seconds <= 0:
        return 0

    pass_started_ms = get_epoch_timestamp_in_ms()
    cutoff_ms = pass_started_ms - int(after_seconds * 1000)
    # None means "could not read this pass": see the sibling sweep above.
    connector_active: dict[str, bool | None] = {}
    republished = 0
    considered = 0
    still_queued = 0
    backed_off = 0
    rate_limited_waiting = 0
    rate_limited_resent = 0
    backlog: LaneBacklog | None = None
    backlog_read = False

    async def _lane_backlog() -> LaneBacklog | None:
        """The broker's view, read on first use; None if it cannot be read this pass."""
        nonlocal backlog, backlog_read
        if not backlog_read:
            backlog_read = True
            if read_backlog is not None:
                try:
                    backlog = await read_backlog()
                except Exception as e:
                    # The type as well: a timeout's own message is empty.
                    logger.warning(
                        "Could not read the indexing queue's backlog, so this "
                        "pass decides on age and back-off alone: %s: %s",
                        type(e).__name__, e,
                    )
        return backlog

    async def _is_active(connector_id: str) -> bool:
        if connector_id not in connector_active:
            try:
                instance = await graph_provider.get_document(
                    connector_id, CollectionNames.APPS.value, raise_on_error=True
                )
            except Exception as e:
                # Remembered for this pass rather than retried per record, for
                # the same reason as the sweep above.
                logger.warning(
                    "Could not read connector %s, so leaving its records for the "
                    "next pass: %s", connector_id, error_text(e)
                )
                connector_active[connector_id] = None
            else:
                # A connector or knowledge base being deleted owns its records' fate: a
                # re-sent event would index content the delete is about to remove.
                # One on hold is passed over: its records are sent once the hold has ended.
                connector_active[connector_id] = bool(
                    instance
                    and instance.get("isActive", False)
                    and instance.get("status") != APP_STATUS_DELETING
                    and not await work_held(org_id, connector_id, models=True)
                )
        # Unreadable is not active either: the record waits for the next pass.
        return connector_active[connector_id] is True

    async def _still_parked_behind_a_twin(record: dict[str, Any], record_key: str) -> bool:
        """Whether something can still release this parked copy: another live record of its org
        holding the same content whose indexing is still ahead (``will_promote_queued_copies``:
        indexing in flight; a twin that is indexed and still enriching has already released its copies), unless it is itself only QUEUED
        on an active connector, a copy like this one. A QUEUED one on a connector that is not
        active counts (off, or being deleted: a delete can be put back). Promotion runs once, so
        a finished or failed twin never releases the copy again; the copy is then sent like any
        stranded record, and dedup reuses a finished twin rather than indexing it twice. A copy
        whose twin was deleted, say with its connector, is sent the same way, as are the copies
        left behind with it: the handler parks all but one behind that one. A failed read keeps
        it parked."""
        try:
            holders = await graph_provider.get_records_by_virtual_record_id(
                str(record["virtualRecordId"]), raise_on_error=True
            )
            for key in holders or []:
                if key == record_key:
                    continue
                twin = await graph_provider.get_document(key, CollectionNames.RECORDS.value, raise_on_error=True)
                # The lookup spans orgs; this pass is the copy's org.
                if not twin or twin.get("orgId") != org_id or not is_live_record(twin):
                    continue
                if twin.get("indexingStatus") == ProgressStatus.QUEUED.value:
                    if not await _is_active(str(twin.get("connectorId") or "")):
                        return True
                elif will_promote_queued_copies(twin):
                    return True
        except Exception as e:
            logger.warning("Could not look up the twins of parked record %s, so leaving it parked: %s", record_key, error_text(e))
            return True
        return False

    async def _resend(
        record: dict[str, Any],
        record_key: str,
        event_type: str,
        payload: dict[str, object],
        *,
        claim: dict[str, Any],
        undo: dict[str, Any],
        still_needed: Callable[[Mapping[str, Any]], Awaitable[bool]] | None = None,
    ) -> bool:
        """Send the record's event again under its lease; True once it is sent."""
        record_owner = f"stranded:{uuid4().hex}"
        record_pool = f"record:{record_key}"
        lock_held = False
        try:
            if concurrency_manager is not None:
                lock_held = await concurrency_manager.try_acquire(
                    record_pool,
                    record_owner,
                    1,
                    messaging_env.concurrency_lease_seconds,
                )
                if not lock_held:
                    # Someone is working on it after all.
                    return False

            # The scan's snapshot may be old: while it waited on other lookups the record can have been processed, handed
            # back for a provider's wait and released. Read it again under the lease, before claiming or publishing.
            try:
                fresh = await graph_provider.get_document(
                    record_key, CollectionNames.RECORDS.value, raise_on_error=True
                )
            except Exception as exc:
                # A read that failed is not "no wait": the delayed message may still be in the broker, and sending another
                # now would call the provider before it said it can serve. Left for the next pass.
                logger.warning("Could not re-read stranded record %s under its lease; skipping it this pass: %s", record_key, error_text(exc))
                return False
            if fresh is not None and is_deferred_until_later(fresh, get_epoch_timestamp_in_ms()):
                return False
            if still_needed is not None and (fresh is None or not await still_needed(fresh)):
                return False  # the hand-off was recorded (or the record moved) while the scan waited

            # The marker is a durable claim written BEFORE the send, not
            # a receipt written after it. Written after, a Neo4j failure
            # following a successful Redis send left the record eligible
            # again next tick -- one duplicate event per minute, per
            # record, for as long as the consumer had not yet moved it
            # out of QUEUED/NOT_STARTED. Under a backlog that is a
            # feedback loop: every tick inflates the very backlog that
            # is delaying the consumer. Claiming first bounds it: if the
            # claim cannot be persisted, nothing is sent this tick.
            # Deliberately not updatedAtTimestamp: that field means
            # "when the record last changed" and connectors write it, so
            # a recovery sweep must not move it.
            # The claim holds only while the row still has the status and the
            # back-off fields the scan read (compare-and-set): a second sweeper,
            # or a job that re-queues records, that claimed or moved the row
            # since then wins, and this one sends nothing. A claim that only
            # wrote the fields would let both of them send.
            snapshot = {name: record.get(name) for name in _CLAIM_SNAPSHOT_FIELDS}
            try:
                claimed = await graph_provider.update_node_fields_if_match(
                    record_key, CollectionNames.RECORDS.value, claim, snapshot
                )
            except Exception as claim_exc:
                # Skipped this tick rather than risk re-sending it every tick. The class of the failure, not its text (a driver's can carry data).
                error_class.log_failure(
                    logger, "stranded_republish.claim_failed", claim_exc, include_error_text=False, record_id=record_key, op="claim",
                )
                return False
            if not claimed:
                logger.info(
                    "Stranded record %s changed since the scan read it (claimed by another sweep, or moved); not sent by this one",
                    record_key,
                )
                return False

            try:
                await run_coordination(
                    producer.send_event(
                        topic=Topic.RECORD_EVENTS.value,
                        event_type=event_type,
                        payload=payload,
                        key=str(record_key),
                    )
                )
            except Exception:
                # The claim is already persisted, so without this the
                # record would wait out a back-off for a send that
                # never happened. Putting back what was there (best
                # effort) lets the next tick retry; if even that fails
                # the record still only waits one back-off -- bounded
                # either way.
                try:
                    await graph_provider.update_node(
                        record_key, CollectionNames.RECORDS.value, undo
                    )
                except Exception as clear_exc:
                    logger.warning(
                        "Could not undo republish claim for %s after a "
                        "failed send; it will retry after its back-off: %s",
                        record_key,
                        error_text(clear_exc),
                    )
                raise
            return True
        except Exception as exc:
            logger.error(
                "Failed to re-publish stranded record %s: %s",
                record_key,
                error_text(exc),
            )
            return False
        finally:
            if lock_held and concurrency_manager is not None:
                try:
                    await concurrency_manager.release(record_pool, record_owner)
                except Exception as release_exc:
                    logger.warning(
                        "Failed to release stranded-record lease for %s: %s",
                        record_key,
                        error_text(release_exc),
                    )

    connector_ids: list[str] | None = None
    unowned_set = frozenset(unowned_connectors)
    foreign_org_rows = 0          # waiting rows this pass read on the org's connectors that belong to another org (counted, never sent)

    async def _pages_in_status(status_value: str) -> AsyncGenerator[list[dict], None]:
        """The org's records waiting in ``status_value``, connector by connector, each connector's in key order after the last key read.

        A page is a seek of one index, so its cost is its own size however many records the store holds, and a record that leaves the
        status while the walk runs shifts nothing (an offset paged walk skipped the next record for each one that left). Only the
        connectors the loop below would look at are walked: it skips a record whose connector is not active, and a connector that is
        not the org's has no records here. A page that cannot be read ends that connector's walk, said once: it is not an empty page,
        and nothing is sent from a page that was not read. The org's connectors that cannot be listed raise: the pass of the org is
        reported failed, not taken for "nothing waiting"."""
        nonlocal connector_ids, foreign_org_rows
        if connector_ids is None:
            # The org's connectors, and the connectors that belong to no org at all (a legacy app with no org link and no orgId): their records name
            # their org themselves, and the page read filters on it, so each org sees only its own.
            connector_ids = sorted({*(owned_connectors if owned_connectors is not None else await org_connector_ids(graph_provider, org_id, page_size)), *unowned_connectors})
        for connector_id in connector_ids:
            if not await _is_active(connector_id):
                continue
            walk = _WaitingWalk()
            try:
                async for page in _waiting_record_pages(
                    graph_provider, logger, org_id=org_id, connector_id=connector_id, status=status_value, page_size=page_size,
                    count_foreign=connector_id not in unowned_set, walk=walk,
                ):
                    yield page
            finally:
                foreign_org_rows += walk.foreign_org_rows
            if walk.index_not_ready:
                return          # the index is missing or populating: this walk is skipped for the pass

    split_said = False
    walk_forced_said: list[bool] = []

    async def _backfill_some() -> None:
        """A few pages of the waiting-marker backfill per pass, then the cycle's result: two cycles in a row that repaired nothing end the legacy walk's duty."""
        budget = waiting_backfill_pages_per_pass()
        if budget <= 0:
            return
        nonlocal connector_ids
        if connector_ids is None:
            connector_ids = sorted({*await org_connector_ids(graph_provider, org_id, page_size), *unowned_connectors})
        state = _BACKFILL_STATES.setdefault(org_id, BackfillState())
        active = [c for c in connector_ids if await _is_active(c)]
        await backfill_waiting_markers(graph_provider, logger, org_id, active, state, page_size=page_size, max_pages=budget, now_ms=pass_started_ms)
        if state.cycle_done(active):
            state.restart()
            _BACKFILL_CLEAN_CYCLES[org_id] = _BACKFILL_CLEAN_CYCLES.get(org_id, 0) + 1 if state.last_cycle_repaired == 0 else 0
            logger.info(
                "Waiting-marker backfill cycle finished: %s record(s) repaired; %s clean cycle(s) in a row. This count is a hint only: the legacy walk may be turned off "
                "(STRANDED_SWEEP_LEGACY_WALK) once every replica runs a release that keeps the marker, which no count can show.",
                state.last_cycle_repaired, _BACKFILL_CLEAN_CYCLES[org_id],
            )

    async def _pages_split(status_value: str, seen: set[str]) -> AsyncGenerator[list[dict], None]:
        """The records of the org waiting in ``status_value`` that the rule can send, read from the indexes that hold only them: those queued at or before the age cutoff
        (per connector), those whose rate-limit wait has ended (per org), and the uploads the sweep may re-send (per connector). Each read is a seek whose cost is its own
        page. A record already yielded this pass (``seen``) is not yielded again. A record without the waiting marker, or whose queue time is not a number, is in none of
        them: ``_pages_in_status`` finds those while the legacy walk is on. An index that is not usable ends the reads of this kind for the pass, said once."""
        nonlocal connector_ids, split_said
        if connector_ids is None:
            connector_ids = sorted({*await org_connector_ids(graph_provider, org_id, page_size), *unowned_connectors})

        async def walk(kind: str, connector_id: str | None, bound: float) -> AsyncGenerator[list[dict], None]:
            nonlocal split_said
            cursor: tuple[float, str] | None = None
            while True:
                try:
                    page = await graph_provider.get_waiting_split_page(org_id, kind, status_value, connector_id, bound, cursor, page_size)
                except GraphIndexNotReady:
                    if not split_said:
                        split_said = True
                        logger.warning("The index of the %s waiting records is not usable; its reads are skipped this pass", kind)
                    return
                except Exception as exc:
                    logger.warning("Could not read the %s waiting records%s; leaving them for the next pass: %s", kind,
                                   f" of connector {connector_id}" if connector_id else "", type(exc).__name__)
                    return
                fresh = [r for r in page if (r.get("_key") or r.get("id")) not in seen]
                seen.update(r.get("_key") or r.get("id") for r in fresh)
                if fresh:
                    yield fresh
                if getattr(page, "rows_read", len(page)) < page_size or not getattr(page, "last_key", None):
                    return
                cursor = (getattr(page, "last_clock", None) or 0, page.last_key)

        for connector_id in connector_ids:
            if not await _is_active(connector_id):
                continue
            for kind, bound in (("due", float(cutoff_ms)), ("upload", 0.0)):
                async for rows in walk(kind, connector_id, bound):
                    yield rows
        async for rows in walk("deferral", None, float(pass_started_ms)):
            yield rows

    async def _pages_waiting(status_value: str) -> AsyncGenerator[list[dict], None]:
        """The waiting records the loop below looks at: the legacy walk of the whole waiting set while it is on (``stranded_legacy_walk_enabled``), then the seeks of
        ``_pages_split`` for what the walk did not yield. With the walk off, the seeks alone: the cost of a pass is the size of what can be sent, not of what waits."""
        if stranded_legacy_walk_enabled() or _BACKFILL_CLEAN_CYCLES.get(org_id, 0) < 2:
            # The walk yields every waiting record of the connectors, so the seeks, which read subsets of them, would only repeat it: nothing is kept between pages.
            if not stranded_legacy_walk_enabled() and not walk_forced_said:
                walk_forced_said.append(True)
                logger.warning(
                    "STRANDED_SWEEP_LEGACY_WALK is off but the walk of the waiting records is still running for this organisation: two backfill cycles in a row have not yet "
                    "repaired nothing (STRANDED_WAITING_BACKFILL_PAGES is %s; 0 disables the backfill, which then never lets the walk go quiet).",
                    waiting_backfill_pages_per_pass(),
                )
            async for rows in _pages_in_status(status_value):
                yield rows
            return
        async for rows in _pages_split(status_value, set()):
            yield rows

    async def _pages_awaiting_handoff() -> AsyncGenerator[list[dict], None]:
        """INDEXED records still waiting for classification (QUEUED; deferred to first use): a keyset page per set through
        ``get_extraction_waiting_page`` (a seek of the set's own index, so a page costs a page). The walk spends
        ``handoff_budget_seconds`` (the pass's share of the interval by default), measured as it goes over the page reads, the
        stage-state reads and the sends together; it keeps its place in the cluster's store, so whichever pod takes the recovery
        lease next goes on from there. A cycle over both sets ends the walk until ``after_seconds`` later (a lost hand-off cannot
        be younger). Whether the hand-off is really lost (no stage state) is asked per record."""
        if handoff_lost is None:
            return
        store = handoff_walk_store or _MemoryWalkStore()
        walk = await store.load(org_id)
        if walk.finished_at is not None and pass_started_ms - walk.finished_at < after_seconds * 1000:
            return
        if handoff_budget_seconds is not None:
            budget = handoff_budget_seconds
        else:
            budget = messaging_env.stale_recovery_interval_seconds * HANDOFF_WALK_SHARE
        started = _walk_clock()
        while walk.kind < len(EXTRACTION_WAITING_KINDS):
            page = await graph_provider.get_extraction_waiting_page(
                org_id, EXTRACTION_WAITING_KINDS[walk.kind], walk.after_key, page_size,
            )
            if page:
                walk.after_key = page[-1].get("_key") or page[-1].get("id") or walk.after_key
                yield page
            if len(page) < page_size:
                walk.kind += 1
                walk.after_key = None
            if _walk_clock() - started >= budget:
                await store.save(org_id, walk)
                return  # the next pass goes on from here
        walk.kind, walk.after_key, walk.finished_at = 0, None, pass_started_ms
        await store.save(org_id, walk)

    # Per connector that is on: when it was last turned on.
    enabled_at: dict[str, object] = {}

    async def _pages_parked_while_off() -> AsyncGenerator[list[dict], None]:
        """Per connector that is on, so neither a paused connector's parked
        backlog nor a manual-indexing connector's AUTO_INDEX_OFF records
        (no reason) is read on every pass; each read is a seek in the
        (connectorId, indexingStatus, reason, key) index."""
        # The organisation's apps are the ones it is linked to, not the ones whose document names it: an app written before documents carried
        # an orgId is still this organisation's, and an app of no organisation is nobody's to sweep.
        for app in await graph_provider.get_org_apps(org_id, active_only=True, raise_on_error=False) or []:
            if key := app.get("_key") or app.get("id"):
                enabled_at[key] = app.get("enabledAtTimestamp")
        for connector_id in list(enabled_at):
            # "" rather than None, so the first page has the key predicate
            # too: Neo4j uses a composite index only when every property in
            # it has one.
            after_key = ""
            release = False
            while True:
                try:
                    page = await graph_provider.get_documents_paginated(
                        CollectionNames.RECORDS.value,
                        limit=page_size,
                        # Only the turn-off's reason: AUTO_INDEX_OFF from a
                        # connector's indexing filters has none.
                        filters=_parked_while_off_filters(connector_id),
                        sort_field="_key",
                        raise_on_error=False,
                        after_key=after_key,
                    )
                except GraphIndexNotReady:
                    platform_events.emit("recovery.index_not_ready.skipped", sweep="stranded_parked")
                    break      # the index is missing or populating: this walk is skipped for the pass (the provider said so, once)
                if not page:
                    break
                if after_key == "" and manual_indexing is not None:
                    try:
                        release = await manual_indexing(connector_id)
                    except Exception as exc:
                        logger.warning("Stranded sweep: manual indexing of connector %s unreadable, its parked records skipped: %s", connector_id, type(exc).__name__)
                        break
                # The org is not in the filter: a filter that is not a property of the index would sit in the keyset's ORDER BY
                # (Neo4j reads index order only when it names the index's properties in sequence) and every page would sort the
                # connector's matches. The connector is the org's already (``get_org_apps``); a row that names another org is dropped here.
                mine = [row for row in page if org_of(row) == org_id]
                if release:
                    # Manual indexing on, read after a turn-on that could not read it: the records are released as that
                    # turn-on would have released them (the parked reason cleared, nothing sent), to wait for a manual index.
                    if mine:
                        try:
                            await graph_provider.update_nodes_fields_if_match(
                                CollectionNames.RECORDS.value,
                                [
                                    (key, {"reason": None}, _parked_while_off_filters(connector_id))
                                    for row in mine if (key := row.get("_key") or row.get("id"))
                                ],
                            )
                        except Exception as exc:
                            logger.warning("Stranded sweep: releasing the parked records of manual connector %s failed: %s", connector_id, type(exc).__name__)
                            break
                elif mine:
                    yield mine
                after_key = page[-1].get("_key") or page[-1].get("id")
                if len(page) < page_size or not after_key:
                    break

    try:
        await _backfill_some()
    except Exception as exc:                  # the backfill is an addition: a failure of it must not stop the sweep
        logger.warning("Waiting-marker backfill failed this pass: %s", type(exc).__name__)

    for status_value, pages in (
        (ProgressStatus.QUEUED.value, _pages_waiting(ProgressStatus.QUEUED.value)),
        (ProgressStatus.NOT_STARTED.value, _pages_waiting(ProgressStatus.NOT_STARTED.value)),
        (ProgressStatus.AUTO_INDEX_OFF.value, _pages_parked_while_off()),
        (_HANDOFF_WALK, _pages_awaiting_handoff()),
    ):
        parked_while_off = status_value == ProgressStatus.AUTO_INDEX_OFF.value
        awaiting_handoff = status_value == _HANDOFF_WALK
        async for page in pages:
            for record in page:
                record_key = record.get("_key") or record.get("id")
                connector_id = record.get("connectorId")
                if parked_while_off and not is_live_record(record):
                    continue
                # Uploads are otherwise left alone: a new one waits on its file
                # reaching storage. A restored file's content is already there,
                # and its restore was the only thing that would have queued it;
                # so is a pushed record's (see republish_eligible).
                # An indexed record has its file already, uploads included: only the hand-off check below decides.
                eligible, restored_upload = (True, False) if awaiting_handoff else republish_eligible(record, status_value)
                if (
                    not record_key
                    or not connector_id
                    or not eligible
                    # A stub for an ancestor that was never synced: nothing to
                    # index, and the connector refuses to stream it.
                    or record.get("isPlaceholder")
                ):
                    continue

                # Put back in line by the handler because its source
                # rate-limited it. Its event was acknowledged then, so neither
                # the age, the back-off nor the queue's backlog says anything
                # about it: the not-before time is the whole rule. A record
                # parked while its connector was off since then keeps the
                # parked rules below (its turn-on clock), even if the wait's
                # fields are still on it.
                if is_deferred_until_later(record, pass_started_ms):
                    continue
                due = None if parked_while_off else deferral_due(record, pass_started_ms)
                if due is not None:
                    if not due:
                        rate_limited_waiting += 1
                    elif await _is_active(connector_id):
                        event_type, payload = record_event(
                            record,
                            record_key=record_key,
                            connector_id=connector_id,
                            restored_upload=restored_upload,
                        )
                        if await _resend(
                            record,
                            record_key,
                            event_type,
                            payload,
                            # The wait is acted on: the flag goes with the claim (retryNotBefore stays, it is the handler's own state).
                            claim={"lastRepublishedAt": get_epoch_timestamp_in_ms(), DEFERRAL_PENDING_FIELD: None},
                            undo={"lastRepublishedAt": record.get("lastRepublishedAt"), DEFERRAL_PENDING_FIELD: record.get(DEFERRAL_PENDING_FIELD)},
                        ):
                            rate_limited_resent += 1
                    continue

                # Aged from the newest of the platform's own clocks, so any one
                # being fresh keeps the row out. queuedAtTimestamp is when the
                # row was last put in line for indexing (a connector save that
                # asks for indexing, the compare-and-set to QUEUED after a
                # publish, a retry). updatedAtTimestamp counts only for a
                # row without one (written before it existed): it says nothing
                # about the row's event. Connectors may fill it with
                # source-system time (a Jira issue last edited a year ago), and
                # a sync rewrites it on every save, changed or not, so on a
                # source synced more often than the minimum age a lost event
                # was never re-sent.
                # lastRepublishedAt is our own: publishing changes nothing about
                # the row, so without it a record stays eligible and every tick
                # sends another copy of the same event -- worst precisely when
                # the consumer is backlogged, which is the case this sweep
                # exists for.
                # A record parked while its connector was off is also aged
                # from when the connector was turned on again: until then the
                # appEnabled re-queue is sending it, and a copy from here
                # would reach the consumer twice. Its own clocks are of the
                # park, often hours older.
                queued_at = record.get("queuedAtTimestamp")
                if awaiting_handoff:
                    # Aged from its indexed write: its queuedAtTimestamp is the indexing wait, long over.
                    queued_at = record.get("lastIndexTimestamp")
                    if not _is_clock(queued_at):
                        continue
                # Unset or malformed: one bad clock must not hide the others.
                clocks = [
                    float(value)
                    for value in (
                        queued_at,
                        None if _is_clock(queued_at)
                        else record.get("updatedAtTimestamp") or record.get("createdAtTimestamp"),
                        record.get("lastRepublishedAt"),
                        enabled_at.get(connector_id) if parked_while_off else None,
                    )
                    if _is_clock(value)
                ]
                if not clocks:
                    continue
                last_touched_at = max(clocks)
                if last_touched_at > cutoff_ms:
                    continue

                if not await _is_active(connector_id):
                    # The sweep above owns these; moving them here would race it.
                    continue

                # A parked copy is released by its twin's completion only while
                # QUEUED; one parked while its connector was off never is. One
                # whose twin is gone has nothing left to release it.
                if (
                    not parked_while_off
                    and not awaiting_handoff
                    and is_parked_duplicate(record, restored_upload=restored_upload)
                    and await _still_parked_behind_a_twin(record, record_key)
                ):
                    continue

                if awaiting_handoff:
                    # A copy that still carries a stale deferral flag owes its enrichment and is settled with its twin: only waits.
                    if record.get("classifyOwed") or record.get("entitiesOwed"):
                        continue
                    try:
                        if not await handoff_lost(record):  # type: ignore[misc]
                            continue
                    except Exception as exc:  # one record's unreadable stage state must not end the organisation's walk
                        logger.warning("Could not tell whether the hand-off of %s was lost: %s", record_key, type(exc).__name__)
                        continue
                considered += 1
                republishes = _republishes_since_queued(
                    record,
                    record.get("lastIndexTimestamp") if awaiting_handoff
                    else (enabled_at.get(connector_id) if parked_while_off else None),
                )
                if pass_started_ms - last_touched_at < _republish_wait_ms(after_seconds, republishes):
                    backed_off += 1
                    continue

                event_type, payload = record_event(
                    record,
                    record_key=record_key,
                    connector_id=connector_id,
                    restored_upload=restored_upload,
                )

                # Older work still on a lane this record's event could be on
                # means the consumer has not got as far as that event yet. A
                # lane the consumer has paused, or whose head is buffered or in
                # flight, counts: the broker reports what is not finished, not
                # what is not delivered.
                lanes = await _lane_backlog()
                if lanes is not None:
                    oldest_waiting = lanes.oldest_waiting_for(payload)
                    if (
                        oldest_waiting is not None
                        and oldest_waiting <= last_touched_at + STRANDED_QUEUE_CLOCK_ALLOWANCE_MS
                    ):
                        still_queued += 1
                        continue

                if await _resend(
                    record,
                    record_key,
                    event_type,
                    payload,
                    # A wait flag the record still carries (it was queued again after its wait, so the age rule sends it now) goes with this send: the deferral seek
                    # reads the records that carry it, and would read this one on every pass.
                    claim={
                        "lastRepublishedAt": get_epoch_timestamp_in_ms(),
                        "republishCount": republishes + 1,
                        **({DEFERRAL_PENDING_FIELD: None} if record.get(DEFERRAL_PENDING_FIELD) is not None else {}),
                    },
                    undo={
                        "lastRepublishedAt": record.get("lastRepublishedAt"),
                        "republishCount": republishes,
                        **({DEFERRAL_PENDING_FIELD: record.get(DEFERRAL_PENDING_FIELD)} if record.get(DEFERRAL_PENDING_FIELD) is not None else {}),
                    },
                    still_needed=_handoff_still_needed(handoff_lost, record) if awaiting_handoff else None,
                ):
                    republished += 1
                    logger.warning(
                        "Re-published stranded record %s (%s, status %s, "
                        "no consumer picked it up for %.0fs, re-send %d since it was queued)",
                        record_key,
                        record.get("recordName"),
                        status_value,
                        (get_epoch_timestamp_in_ms() - last_touched_at) / 1000,
                        # The count the claim just stored: 1 is a first recovery, a higher one a record whose re-sent events keep not landing.
                        republishes + 1,
                    )

    if foreign_org_rows:
        # Not sent under either org: the connector's owner would send a record under an org it does not belong to, and the record's own org does not own
        # the connector. Visible and fixable (the metric, one line per org and pass) instead of silently left, or silently sent.
        platform_events.emit("recovery.foreign_org_records.seen", count=foreign_org_rows)
        logger.warning(
            "%d waiting record(s) of connectors of this organisation belong to another organisation and were not swept; "
            "their orgId does not match their connector's owner (data inconsistency)",
            foreign_org_rows,
        )
    decided_without_the_queue = backlog_read and backlog is None
    logger.log(
        logging.INFO if considered else logging.DEBUG,
        "Stranded-record sweep: %d considered, %d left alone because their "
        "queue still holds older work, %d re-published, %d waiting out a "
        "back-off%s",
        considered,
        still_queued,
        republished,
        backed_off,
        " (queue not readable; decided on age alone)" if decided_without_the_queue else "",
    )
    if rate_limited_waiting or rate_limited_resent:
        logger.info(
            "Stranded-record sweep: %d record(s) waiting out their source's rate "
            "limit, %d re-sent now that it has passed",
            rate_limited_waiting,
            rate_limited_resent,
        )
    return republished + rate_limited_resent


async def run_pdf_page_limit_audit_once(app_container: IndexingAppContainer, graph_provider: IGraphDBProvider) -> None:
    """The start-up audit of indexed PDFs over the page limit, on the replica that wins the leader lock."""
    from app.modules.indexing.pdf_page_limit_audit import (
        LEASE_KEY,
        LEASE_TTL_SECONDS,
        run_pdf_page_limit_audit,
    )
    from app.modules.indexing.vector_membership_backfill import (
        VectorMembershipBackfillLeaderLock,
    )

    logger = app_container.logger()
    lock = None
    try:
        blob_storage = app_container.blob_storage()
        if inspect.isawaitable(blob_storage):
            blob_storage = await blob_storage
        lock = VectorMembershipBackfillLeaderLock(
            logger, await MessagingUtils._get_redis_config(app_container), f"pdf_page_limit_audit:{uuid4().hex}",
            ttl_seconds=LEASE_TTL_SECONDS, key=LEASE_KEY,
        )

        async def read_prefix(vrid: str, org_id: str, max_bytes: int) -> tuple[bytes, int | None] | None:
            return await blob_storage.read_stored_prefix(vrid, org_id, max_bytes)

        await run_pdf_page_limit_audit(
            app_container.config_service(), graph_provider, read_prefix, logger, lock=lock,
        )
    except Exception:
        logger.error("PDF page-limit audit failed", exc_info=True)
    finally:
        if lock is not None:
            await lock.close()


async def run_stale_recovery_loop(
    app_container: IndexingAppContainer,
    graph_provider: IGraphDBProvider,
) -> None:
    """Continuously repair records abandoned by crashes or timed-out workers."""
    logger = app_container.logger()
    startup_grace = max(
        0.0,
        messaging_env.stale_recovery_startup_grace_seconds,
    )
    if startup_grace:
        logger.info(
            "Delaying stale-record recovery for %.0fs during rollout",
            startup_grace,
        )
        await asyncio.sleep(startup_grace)

    # On its own timer, so a slow lap or a paused sweep never makes the published result stale.
    membership_task = spawn_detached(run_membership_publisher(app_container))
    try:
        while True:
            await recover_in_progress_records(app_container, graph_provider)
            await asyncio.sleep(
                max(1.0, messaging_env.stale_recovery_interval_seconds)
            )
    finally:
        membership_task.cancel()
        await asyncio.gather(membership_task, return_exceptions=True)


async def run_membership_publisher(app_container: IndexingAppContainer) -> None:
    """Publish which members of this service's consumer groups follow the stored-write protocol.

    The check runs on its own 30 s timer, apart from the recovery lap and every sweep, under the
    cluster-wide ``artifact-membership`` lease (one checker at a time); each writer has its own
    key, so a briefly doubled leader or an ex-leader cannot hide a finding.
    """
    from app.services.messaging import membership as membership_module
    from app.services.messaging.config import MessageBrokerType
    from app.services.redis.config import RedisConnectionConfig
    from app.services.redis.connection_provider_factory import get_redis_provider

    logger = app_container.logger()
    config_service = app_container.config_service()
    broker_type = get_message_broker_type()
    if broker_type == MessageBrokerType.POSTGRES:
        # The queue keeps no durable record of its members: a claim is gone once acked, and a consumer parked on LISTEN
        # writes nothing, so an older pod between records leaves no trace for this leader or the next. Nothing in the
        # database keeps an older build from connecting either. With no proof, nothing is published: the result stays
        # stale, which holds artifact reads and pauses stored-record retention.
        logger.info(
            "Indexing membership is not published for the %s broker: artifact reads stay on the stored record "
            "and stored-record retention stays paused",
            broker_type.value,
        )
        return
    owner = f"membership:{uuid4().hex[:12]}"
    lease_seconds = max(90.0, 3 * membership_module.CHECK_PERIOD_SECONDS)

    def manager() -> Any:  # noqa: ANN401
        consumers = getattr(app_container, "kafka_consumers", [])
        return getattr(consumers[0][1], "concurrency_manager", None) if consumers else None

    async def is_leader() -> bool:
        leases = manager()
        if leases is None:
            return True
        if await leases.renew("artifact-membership", owner, lease_seconds):
            return True
        return bool(await leases.try_acquire("artifact-membership", owner, 1, lease_seconds))

    async def check(groups: dict[str, list[str]]) -> membership_module.UntaggedMembers:
        if broker_type == MessageBrokerType.KAFKA:
            from aiokafka.admin import AIOKafkaAdminClient

            from app.services.messaging.kafka.config.kafka_config import (
                kafka_security_kwargs,
            )

            cfg = await MessagingUtils.create_producer_config_from_service(config_service, client_id="membership_check")

            def factory() -> Any:  # noqa: ANN401
                return AIOKafkaAdminClient(
                    bootstrap_servers=",".join(cfg.bootstrap_servers),
                    client_id=f"{cfg.client_id}-admin",
                    **kafka_security_kwargs(ssl_enabled=cfg.ssl, sasl=cfg.sasl),
                )

            # Kafka's check has no idle notion: every member it lists is live.
            names = await membership_module.kafka_untagged(factory, list(groups))
            return membership_module.UntaggedMembers(live=names, including_idle=names)
        redis_config = await MessagingUtils._get_redis_config(app_container)
        provider = get_redis_provider(RedisConnectionConfig.from_redis_config(redis_config))
        redis = provider.get_client()
        streams = await membership_module.redis_group_streams(redis, groups)
        return await membership_module.redis_untagged(redis, streams)

    publisher = membership_module.MembershipPublisher(
        logger,
        check,
        lambda key, entry, ttl: membership_module.publish_entry(config_service, key, entry, ttl),
        holder=owner,
        is_leader=is_leader,
    )
    await publisher.run()


class _Closable(Protocol):
    async def cleanup(self) -> None: ...


async def _stop_consumers_then_shared_resources(
    consumers: list[tuple[Any, ...]],
    logger: logging.Logger,
    *,
    also_close: tuple[_Closable | None, ...] = (),
    during: str = "",
) -> None:
    """Stop every consumer, then close each resource they use, once.

    The record consumer and every stage consumer share one lease manager, retry
    tracker and retry producer. A consumer that is still stopping renews leases,
    counts deliveries and re-queues through them, so none may close before the
    last consumer has stopped.

    The consumers stop together: each drains for up to SHUTDOWN_TASK_TIMEOUT, and
    one after another their drains would outlast the process monitor's wait, so
    the records still running would be killed and counted as crashes.
    """
    results = await asyncio.gather(*(item[1].stop() for item in consumers), return_exceptions=True)
    for item, result in zip(consumers, results, strict=True):
        name = item[0]
        if isinstance(result, Exception):
            logger.error("Error stopping %s consumer%s: %s", name, during, result)
        elif isinstance(result, BaseException):
            raise result
        else:
            logger.info("%s message consumer stopped%s", str(name).title(), during)

    # Injected into the consumers but owned by start_kafka_consumers: consumer.stop()
    # does not close them (that broke restart).
    resources: list[tuple[str, _Closable | None]] = []
    for item in consumers:
        name, consumer = item[0], item[1]
        resources.extend(
            (f"{name} {attr}", cast("_Closable | None", getattr(consumer, attr, None)))
            for attr in ("concurrency_manager", "retry_manager")
        )
        if len(item) > 2:
            resources.append((f"{name} retry producer", cast("_Closable | None", item[2])))
    resources.extend(("shared consumer resource", resource) for resource in also_close)
    closed: set[int] = set()
    for label, resource in resources:
        if resource is None or id(resource) in closed:
            continue
        closed.add(id(resource))
        try:
            await resource.cleanup()
        except Exception as exc:
            logger.error("Error closing %s%s: %s", label, during, error_text(exc))


# The connector service creates the collections on a first start; indexing waits for it.
_SCHEMA_RETRY_FIRST_S = 2.0
_SCHEMA_RETRY_MAX_S = 60.0
# Missing stage topics usually wait on an operator (topic ACLs, or creating them by hand).
_TOPIC_RETRY_FIRST_S = 30.0
_TOPIC_RETRY_MAX_S = 300.0


async def _check_redis_eviction_policy(app_container: Any, logger: logging.Logger) -> None:  # noqa: ANN401
    """Tell the admin when Redis may evict the keys indexing keeps there (replay set, pause counters, budgets), and
    stop the start on an ``allkeys-*`` policy. The result is also what ``/health`` reports."""
    from app.modules.indexing.replay_set import check_main_redis_eviction_policy

    await check_main_redis_eviction_policy(app_container.config_service(), logger, "indexing")


def note_deferral_fields_write(logger: logging.Logger) -> None:
    """Say at start-up that records are being given the deferral fields, and what that commits the deployment to."""
    if messaging_env.record_deferral_fields_write:
        logger.info(
            "RECORD_DEFERRAL_FIELDS_WRITE is on: records handed back for a model provider's rate limit are given "
            "deferredUntilMs and rateLimitedSinceMs. Every process must run a release whose record schema lists them, and "
            "the deployment must not be rolled back past this release (a record carrying them cannot be written on an "
            "older schema)."
        )


async def _ensure_pipeline_schema(graph_provider: IGraphDBProvider, logger: logging.Logger) -> None:
    """Wait until the graph holds the schema indexing writes against.

    Retries instead of failing the startup: where nothing restarts the process, exiting would
    stop indexing for good, and where something does it would only repeat the wait.
    """
    delay = _SCHEMA_RETRY_FIRST_S
    while True:
        try:
            await graph_provider.ensure_pipeline_schema()
            logger.info("Graph schema for the indexing pipeline is in place")
            return
        except Exception as e:
            logger.error("Graph schema for the indexing pipeline is not ready (%s); retrying in %.0fs", error_text(e), delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, _SCHEMA_RETRY_MAX_S)


def _indexing_worker_count() -> int:
    """Uvicorn worker processes running this service side by side (each with its own consumers)."""
    return indexing_worker_count()


_CELL_TICK_S = 5.0


def _record_sources(env_index: int | None) -> RecordSources | None:
    """The signals adaptive record concurrency reads, or ``None`` when this process runs static limits (see ``resolve_record_mode``)."""
    if resolve_record_mode(env_index) is not RecordMode.ADAPTIVE:
        return None
    return RecordSources(
        keys=ProcessKeys(), lead=get_default_lead_meter(), writes=get_default_vector_write_stats(),
        feedback=get_default_downstream_feedback(),
    )


async def _publish_cell_stats(claim: CellClaim, governor: ResourceGovernor) -> None:
    """Write this cell's stats file every tick, so any worker can serve the merged ``/health``."""
    while True:
        worker = getattr(container, "worker_loop", None)
        failure = worker.failure if isinstance(worker, WorkerLoop) else None
        try:
            stats = await run_for_health(governor.stats)
            write_cell(
                claim,
                stats,
                loop_failure=type(failure).__name__ if failure is not None else None,
                tick_s=_CELL_TICK_S,
            )
        except Exception as exc:  # a missed tick shows as a stale file, which /health reports
            container.logger().warning("Cell stats write failed: %s", error_text(exc))
        await asyncio.sleep(_CELL_TICK_S)


_CELL_CLAIM_RETRY_MAX_S = 5.0


async def _claim_and_publish(app: FastAPI, governor: ResourceGovernor, cells_dir: "Path", workers: int) -> None:
    """Keep trying for an index in the background, then publish this cell's stats.

    A replacement worker can start while every index is still held by the worker it replaces (the
    supervisor retires the old one only after the new one answers). Start-up must not wait for that,
    so the claim goes on after the service is ready and is taken when the old worker lets go.
    """
    logger = container.logger()
    delay = CLAIM_BACKOFF_S * 2 ** (CLAIM_ATTEMPTS - 1)
    while True:
        try:
            claim = process_claim(cells_dir, workers)
        except OSError as exc:
            logger.warning("Could not claim a cell index in %s: %s", cells_dir, error_text(exc))
            return
        if claim is not None:
            break
        if directory_problem(cells_dir) is not None:
            return
        await asyncio.sleep(delay)
        delay = min(delay * 2, _CELL_CLAIM_RETRY_MAX_S)
    app.state.cell_claim = claim
    adopt_claim(claim.index)
    logger.info("Claimed cell index %d after waiting for a free one", claim.index)
    await _publish_cell_stats(claim, governor)


async def _start_cell(app: FastAPI, governor: ResourceGovernor) -> None:
    """Claim this worker's cell index and start publishing its stats.

    A claim that finds every index taken is retried briefly. If it still finds none, this worker logs
    one WARNING and goes on trying in the background, so it publishes as soon as an index is free;
    until then it serves without a cells block.
    """
    app.state.cell_claim = None
    app.state.cell_task = None
    workers = _indexing_worker_count()
    cells_dir = cells_directory() if workers > 1 else None
    if cells_dir is None:
        return
    logger = container.logger()
    claim: CellClaim | None = None
    try:
        for attempt in range(CLAIM_ATTEMPTS):
            claim = process_claim(cells_dir, workers)
            if claim is not None:
                break
            if directory_problem(cells_dir) is not None:
                return  # permanent, and claim_cell has logged why: retrying cannot help
            if attempt < CLAIM_ATTEMPTS - 1:
                await asyncio.sleep(CLAIM_BACKOFF_S * 2**attempt)
    except OSError as exc:
        logger.warning("Could not claim a cell index in %s: %s", cells_dir, error_text(exc))
        return
    if claim is None:
        logger.warning(
            "No free cell index in %s after %d attempts: this worker keeps trying in the background and serves without a cells block until it has one",
            cells_dir, CLAIM_ATTEMPTS,
        )
        app.state.cell_task = spawn_detached(_claim_and_publish(app, governor, cells_dir, workers), name="cell-claim")
        return
    app.state.cell_claim = claim
    adopt_claim(claim.index)  # marks the process for its children; pins it if start-up found every index held
    app.state.cell_task = spawn_detached(_publish_cell_stats(claim, governor), name="cell-stats")


def _stop_cell(app: FastAPI) -> None:
    task = getattr(app.state, "cell_task", None)
    if task is not None:
        task.cancel()
    claim = getattr(app.state, "cell_claim", None)
    if claim is not None:
        claim.release()


def _distributed_leases_wanted() -> bool:
    """On PostgreSQL state the leases are rows in the database, so they are always kept: a stage and a re-index of one record
    exclude each other (``record:<id>``) whatever the capacity switch says."""
    return messaging_env.distributed_concurrency_enabled or uses_pg_state()


async def _start_when_topics_exist(
    admin: IMessageAdmin,
    topics: list[str],
    start_stages: Callable[[], Awaitable[None]],
    logger: logging.Logger,
    what: str = "Pipeline stage",
) -> None:
    # ``start_stages`` stops what it started when it fails, so each attempt starts every stage.
    delay = _TOPIC_RETRY_FIRST_S
    while True:
        await asyncio.sleep(delay)
        try:
            await admin.ensure_topics_exist(topics)
        except Exception as e:
            delay = min(delay * 2, _TOPIC_RETRY_MAX_S)
            logger.error("%s topics %s are still not available (%s); retrying in %.0fs", what, topics, error_text(e), delay)
            continue
        try:
            await start_stages()
            logger.info("%s topics %s are available; consumers started", what, topics)
            return
        except Exception as e:
            delay = min(delay * 2, _TOPIC_RETRY_MAX_S)
            logger.error("Starting the %s consumers failed (%s); retrying in %.0fs", what.lower(), error_text(e), delay)


async def _start_record_title_consumer(
    app_container: IndexingAppContainer,
    admin: IMessageAdmin,
    consumers: list[tuple[str, Any, Any]],
    *,
    broker_type: Any,  # noqa: ANN401
    retry_manager: Any,  # noqa: ANN401
    worker: WorkerLoop,
    logger: logging.Logger,
) -> None:
    """Start the consumer that writes record names into the entity index (record-title-events).

    Outside the record lanes, the fair scheduler and the governor's slots, so a content backlog never
    holds a name back. Optional: records stay indexable without it, so a failure here is logged and retried, never raised.
    """
    topics = [Topic.RECORD_TITLE_EVENTS.value]

    async def start() -> None:
        title_consumer = await build_record_title_consumer(
            app_container, broker_type=broker_type, retry_manager=retry_manager, worker=worker, logger=logger,
        )
        try:
            await title_consumer.start()
        except asyncio.CancelledError:
            await title_consumer.stop()  # not among ``consumers`` yet, so nothing else would close its client
            raise
        except Exception:
            await title_consumer.writer.aclose()
            raise
        # No retry producer of its own: the record consumer's entry owns the shared one.
        consumers.append(("record_title", title_consumer, None))
        logger.info("Record title consumer started: %s", topics[0])

    try:
        await admin.ensure_topics_exist(topics)
        await start()
    except Exception as e:
        logger.error("Record title consumer did not start (%s); retrying in the background", error_text(e))
        setattr(
            app_container,
            "record_title_startup_task",
            spawn_detached(_start_when_topics_exist(admin, topics, start, logger, "Record title")),
        )


PRIORITY_GROUP = "records_priority_consumer_group"
# How long the start waits, once the record consumer is connected, for the priority, stage and title consumers.
_SIDE_CONSUMERS_WAIT_S = 60.0


def _stage_group(stage_name: str) -> str:
    return f"pipeline_{stage_name}_group"




def _indexing_groups(record_config: Any, priority_topic: str, registry: Any) -> dict[str, list[str]]:  # noqa: ANN401
    """Every indexing consumer group this process runs, whether its consumer has started yet or not."""
    return {
        record_config.group_id: list(record_config.topics),
        PRIORITY_GROUP: [priority_topic],
        **{_stage_group(name): [registry.topic_for(name)] for name in registry.names()},
        FOLLOWER_GROUP: [FOLLOWER_TOPIC],
    }


async def _bind_drain_requeue_tracker(
    app_container: IndexingAppContainer,
    retry_manager: Any,  # noqa: ANN401
    logger: logging.Logger,
) -> None:
    """Give the event processor the retry tracker that counts parses the parsing service cut by stopping. Without it
    such a cut is counted as an attempt, so a failure here only costs that."""
    try:
        event_processor = getattr(app_container, "_event_processor", None)
        if not event_processor:
            event_processor = app_container.event_processor()
            if inspect.isawaitable(event_processor):
                event_processor = await event_processor
        event_processor.drain_requeue_tracker = retry_manager
    except Exception as exc:
        # Parses cut by the parsing service stopping are then counted as attempts.
        error_class.log_failure(logger, "index.drain_tracker_bind_failed", exc, level=logging.WARNING, include_error_text=False)


async def start_kafka_consumers(
    app_container: IndexingAppContainer,
    governor: ResourceGovernor | None = None,
) -> list[Any]:
    """Start all message consumers at application level"""
    logger = app_container.logger()
    consumers: list[tuple[str, Any, Any]] = []
    broker_type = get_message_broker_type()
    retry_manager = None
    retry_producer = None
    concurrency_manager = None
    # Every consumer below runs its handlers on this one loop (see WorkerLoop).
    worker = WorkerLoop(logger)
    setattr(app_container, "worker_loop", worker)
    # The indexing consumers connect side by side and take their first message together: one that worked while the
    # others still connected slowed each of them down on the loop they share.
    work_may_begin = asyncio.Event()
    starting: list[asyncio.Task] = []

    try:
        logger.info(f"Starting Record Consumer (broker: {broker_type})...")
        record_consumer_config = await MessagingUtils.create_record_consumer_config(app_container)

        # Create RetryManager for persistent failure retry tracking
        redis_config = await MessagingUtils._get_redis_config(app_container)
        retry_manager = MessagingFactory.create_retry_manager(logger, redis_config)
        await retry_manager.initialize()
        logger.info("RetryManager initialized for %s consumer", broker_type.value)
        await _bind_drain_requeue_tracker(app_container, retry_manager, logger)
        await _bind_fleet_state(app_container, logger)
        set_home_loop(asyncio.get_running_loop())  # the embedding rate bucket's admitter and store calls run here

        if _distributed_leases_wanted():
            concurrency_manager = MessagingFactory.create_lease_manager(logger, redis_config)
            # Fails the startup, like the RetryManager ping above: Redis is a
            # hard requirement for this service on either broker, so degrading
            # here would only mask a Redis that the line above already proved
            # reachable. The in-flight fail-open (see LeaseKind) is unaffected —
            # a Redis that dies *after* startup still leaves capacity leases
            # running under node-local limits.
            await concurrency_manager.initialize()
            logger.info(
                "Distributed indexing concurrency initialized "
                "(global parsing=%d, indexing=%d)",
                messaging_env.max_concurrent_parsing,
                messaging_env.max_concurrent_indexing,
            )

        # Create producer for re-queueing failed messages
        producer_config = await MessagingUtils.create_producer_config_from_service(
            app_container.config_service(),
            client_id="indexing_retry_producer",
        )
        retry_producer = MessagingFactory.create_producer(
            logger=logger,
            config=producer_config,
            broker_type=broker_type,
        )
        await retry_producer.initialize()
        logger.info("Retry producer initialized for %s", broker_type.value)

        # Built before the consumer because it is both the message handler and
        # the consumer's abandonment sink: when a message is discarded without
        # being processed, this is what puts the record into a terminal status
        # instead of leaving it on one no recovery sweep revisits.
        record_event_handler = await KafkaUtils.create_record_event_handler(
            app_container, producer=retry_producer
        )
        connector_off_filter = await app_container.connector_off_filter()
        # Hands back, as they are read, the events that would write vectors of another precision than the
        # indexes hold; its verdict is recomputed in the background.
        precision_filter, precision_task = await start_precision_check(app_container, logger)
        app_container.precision_task = precision_task
        stream_ages = ExternalStreamAges(lambda: janitor_settings_config(app_container))
        # Kept on the container so shutdown can release its Redis client.
        app_container.record_event_handler = record_event_handler

        # Same process-wide singleton the ParsingClient/DoclingClient/
        # EmbeddingServerEmbeddings instances used by this consumer's
        # pipeline default to (see app.services.messaging.backpressure) —
        # passing it explicitly here is what lets the consumer's read loop
        # actually see their 429 signals and hold the work that calls them.
        record_kafka_consumer = MessagingFactory.create_consumer(
            fairness=indexing_fairness(lambda pool: consumer_concurrency.slot_pool_limit(record_kafka_consumer, pool)),
            broker_type=broker_type,
            logger=logger,
            config=record_consumer_config,
            consumer_type=ConsumerType.INDEXING,
            retry_manager=retry_manager,
            producer=retry_producer,
            concurrency_manager=concurrency_manager,
            governor=governor,
            backpressure_coordinator=get_default_backpressure_coordinator(),
            disposition_sink=record_event_handler,
            connector_off_filter=connector_off_filter,
            precision_filter=precision_filter,
            worker=worker,
            stream_ages=stream_ages,
            work_may_begin=work_may_begin,
        )
        consumers.append(("record", record_kafka_consumer, retry_producer))

        record_message_handler = await KafkaUtils.create_record_message_handler(
            app_container,
            producer=retry_producer,
            record_event_service=record_event_handler,
        )
        # Before any consumer starts: a record handled with the leases unbound is guarded by a lock of this process only.
        pipeline_runtime = await _resolve_pipeline_runtime(app_container)
        # A stage writes the stored record under the record's exclusivity lease, as its re-index does.
        pipeline_runtime.record_leases.bind(concurrency_manager)
        record_event_handler.record_leases = pipeline_runtime.record_leases  # lets the abandon sink tell a dead holder from a live one
        # Records that share a virtual record serialise their vector writes and stray sweep on one lease of that virtual record.
        from app.modules.transformers.vectorstore import VectorStore

        VectorStore.vrid_leases = pipeline_runtime.record_leases
        # Bound here and not with the stage publisher below, which waits for the stage topics: a membership resync that a store
        # outage stopped goes back on record-events.
        from app.modules.pipeline.publisher import DeferredPublisher

        membership_sync_publisher = DeferredPublisher()
        membership_sync_publisher.bind(retry_producer, asyncio.get_running_loop())
        VectorStore.membership_sync_publisher = membership_sync_publisher

        # The priority lane: records someone is waiting to read are parsed ahead of the backlog, by the
        # same handler, on small caps of their own. Records stay indexable without it, so a broker that
        # will not create its topic only delays it.
        admin = MessagingFactory.create_admin(logger, producer_config, broker_type)
        priority_topic = Topic.RECORD_EVENTS_PRIORITY.value

        async def start_priority_consumer() -> None:
            priority_config = await MessagingUtils.create_consumer_config(
                app_container,
                "records_priority_consumer_client",
                PRIORITY_GROUP,
                [priority_topic],
                is_indexing=True,
            )
            priority_consumer = MessagingFactory.create_consumer(
                broker_type=broker_type,
                logger=logger,
                config=priority_config,
                consumer_type=ConsumerType.INDEXING,
                retry_manager=retry_manager,
                producer=retry_producer,
                concurrency_manager=concurrency_manager,
                governor=governor,
                backpressure_coordinator=get_default_backpressure_coordinator(),
                disposition_sink=record_event_handler,
                connector_off_filter=connector_off_filter,
                precision_filter=precision_filter,
                priority_lane=PriorityLane(
                    heavy_limit=messaging_env.priority_lane_heavy_limit,
                    light_limit=messaging_env.priority_lane_light_limit,
                    workers=_indexing_worker_count(),
                ),
                worker=worker,
                stream_ages=stream_ages,
                work_may_begin=work_may_begin,
            )
            # The retry producer is owned by the record consumer's entry, so it is closed once.
            entry = (priority_topic, priority_consumer, None)
            consumers.append(entry)
            try:
                await priority_consumer.start(record_message_handler)  # type: ignore[arg-type]
            except Exception:
                consumers.remove(entry)
                try:
                    await priority_consumer.stop()
                except Exception as exc:
                    logger.error("Error stopping the priority consumer after a failed start: %s", error_text(exc))
                raise
            logger.info("Priority record consumer started: %s", priority_topic)

        async def bring_up_priority() -> None:
            try:
                await admin.ensure_topics_exist([priority_topic])
                await start_priority_consumer()
            except Exception as e:
                logger.error(
                    "The priority record consumer did not start (%s). Records are still indexed; reading a record "
                    "before it is indexed waits for it. Retrying in the background.",
                    error_text(e),
                )
                setattr(
                    app_container,
                    "priority_startup_task",
                    spawn_detached(
                        _start_when_topics_exist(
                            admin, [priority_topic], start_priority_consumer, logger, "Priority record"
                        )
                    ),
                )

        # Pipeline stages: one consumer per stage topic, each on its own permits and
        # cluster lease pool, so stage work (classification, entities, ...) never holds an indexing permit.
        pipeline_runtime.queued_copies.bind_copies_promoted(
            record_event_handler.request_code_edge_builds_for_copies
        )
        registry = pipeline_runtime.registry
        stage_topics = [registry.topic_for(name) for name in registry.names()] + [FOLLOWER_TOPIC]
        # Before any stage consumer starts (they may start much later): an indexing membership entry covers these groups.
        expect_groups(_indexing_groups(record_consumer_config, priority_topic, registry))
        stage_producer = retry_producer
        main_loop = asyncio.get_running_loop()
        setattr(
            app_container,
            "provider_hold_task",
            spawn_detached(_run_provider_hold_leader(
                get_fleet_redis(), concurrency_manager, retry_producer, logger,
                after_tick=_on_worker_loop(worker, pipeline_runtime.handler.retry_hold_redrives),
            )),
        )

        window = process_window()
        stage_slots: dict[str, StageSlots] = {}
        if window is not None and window.mode == "on":
            # The stages wait on the model, so their permits follow the widest window.
            stage_slots = {name: StageSlots(base, window) for name, base in pipeline_runtime.stage_limits.items()}
            setattr(
                app_container,
                "llm_window_task",
                spawn_detached(_refresh_stage_slots(list(stage_slots.values()))),
            )

        async def start_stage_consumers() -> None:
            # Bound only once the topics exist: Kafka holds a send to a missing topic for its
            # metadata timeout, and the record handler's hand-off would wait with it.
            pipeline_runtime.publisher.bind(stage_producer, main_loop)
            started: list[tuple[str, Any, Any]] = []
            try:
                for stage_name in registry.names():
                    topic = registry.topic_for(stage_name)
                    stage_config = await MessagingUtils.create_consumer_config(
                        app_container,
                        f"pipeline_{stage_name}_client",
                        _stage_group(stage_name),
                        [topic],
                        is_indexing=True,
                    )
                    stage_consumer = MessagingFactory.create_consumer(
                        broker_type=broker_type,
                        logger=logger,
                        config=stage_config,
                        consumer_type=ConsumerType.INDEXING,
                        retry_manager=retry_manager,
                        producer=stage_producer,
                        concurrency_manager=concurrency_manager,
                        backpressure_coordinator=get_default_backpressure_coordinator(),
                        disposition_sink=pipeline_runtime.handler,
                        # Its cluster lease pool is sized for every worker process, as the record
                        # leases are.
                        stage_admission=StageAdmission(
                            stage=stage_name,
                            limit=pipeline_runtime.stage_limits[stage_name],
                            workers=_indexing_worker_count(),
                            live_limit=stage_slots.get(stage_name),
                        ),
                        worker=worker,
                        work_may_begin=work_may_begin,
                    )
                    # The retry producer is owned by the record consumer's entry, so it is closed once.
                    entry = (topic, stage_consumer, None)
                    consumers.append(entry)
                    started.append(entry)
                    await stage_consumer.start(pipeline_runtime.handler)  # type: ignore[arg-type]
                    logger.info("Pipeline stage consumer started: %s", topic)
                # The follower topic is not a registered stage. Its consumer admits through the SAME gates as
                # the record consumer (the governor and the cluster lease pools the record consumer holds), not
                # a pool of its own: records and followers together never exceed the record-side write concurrency.
                follower_config = await MessagingUtils.create_consumer_config(
                    app_container,
                    "pipeline_followers_client",
                    FOLLOWER_GROUP,
                    [FOLLOWER_TOPIC],
                    is_indexing=True,
                )
                follower_consumer = MessagingFactory.create_consumer(
                    broker_type=broker_type,
                    logger=logger,
                    config=follower_config,
                    consumer_type=ConsumerType.INDEXING,
                    retry_manager=retry_manager,
                    producer=stage_producer,
                    concurrency_manager=concurrency_manager,
                    governor=governor,
                    backpressure_coordinator=get_default_backpressure_coordinator(),
                    worker=worker,
                    work_may_begin=work_may_begin,
                )
                follower_entry = (FOLLOWER_TOPIC, follower_consumer, None)
                consumers.append(follower_entry)
                started.append(follower_entry)
                await follower_consumer.start(pipeline_runtime.followers)  # type: ignore[arg-type]
                logger.info("Pipeline follower consumer started: %s", FOLLOWER_TOPIC)
            except Exception:
                # Stopped and dropped, so a retry starts each stage once.
                for entry in started:
                    consumers.remove(entry)
                    try:
                        await entry[1].stop()
                    except Exception as exc:
                        logger.error("Error stopping %s consumer after a failed start: %s", entry[0], error_text(exc))
                raise

        async def bring_up_stages() -> None:
            try:
                await admin.ensure_topics_exist(stage_topics)
            except Exception as e:
                # Records stay indexable without the stage topics; only the stages wait.
                logger.error(
                    "Pipeline stage topics %s are not available (%s). Records are still indexed and "
                    "searchable; the pipeline stages wait until the topics exist. Create them, or allow this "
                    "client to create topics. Retrying in the background.",
                    stage_topics,
                    error_text(e),
                )
                setattr(
                    app_container,
                    "stage_startup_task",
                    spawn_detached(
                        _start_when_topics_exist(admin, stage_topics, start_stage_consumers, logger)
                    ),
                )
                return
            await start_stage_consumers()

        record_start = spawn_detached(
            record_kafka_consumer.start(record_message_handler), name="record-consumer-start",  # type: ignore[arg-type]
        )
        priority_start = spawn_detached(bring_up_priority(), name="priority-consumer-start")
        title_start = spawn_detached(
            _start_record_title_consumer(
                app_container, admin, consumers,
                broker_type=broker_type, retry_manager=retry_manager, worker=worker, logger=logger,
            ),
            name="record-title-consumer-start",
        )
        stage_start = spawn_detached(bring_up_stages(), name="stage-consumers-start")
        starting += [record_start, priority_start, title_start, stage_start]
        # No limit on the record consumer: on Kafka joining waits for the group's other members. A start that hangs here
        # is reported by the service start's own watch.
        await record_start
        logger.info("Record message consumer started")
        done, late = await asyncio.wait(starting, timeout=_SIDE_CONSUMERS_WAIT_S)
        for task in done:
            task.result()
        if late:
            # Records stay indexable without them; each takes its messages once it is connected.
            logger.error(
                "Consumers still not connected after %.0fs: %s. Records are indexed without them meanwhile.",
                _SIDE_CONSUMERS_WAIT_S, ", ".join(sorted(task.get_name() for task in late)),
            )
            if stage_start in late:
                setattr(
                    app_container, "stage_startup_task",
                    spawn_detached(_retry_late_start(
                        stage_start, _start_when_topics_exist(admin, stage_topics, start_stage_consumers, logger),
                    )),
                )
        setattr(app_container, "late_consumer_starts", list(late))
        work_may_begin.set()

        return consumers
    except BaseException as e:
        if isinstance(e, Exception):
            logger.error(f"Error starting message consumers: {error_text(e)}")
        for task in starting:
            task.cancel()
        await asyncio.gather(*starting, return_exceptions=True)
        await _cancel_startup_tasks(app_container)
        # The started consumers first, then what they share (owned here, whether or
        # not any consumer had started).
        await _stop_consumers_then_shared_resources(
            consumers,
            logger,
            also_close=(concurrency_manager, retry_manager, retry_producer),
            during=" during cleanup",
        )
        # After every consumer that ran on it.
        await worker.aclose()
        raise

async def _close_worker_loop(container: IndexingAppContainer) -> None:
    """Close the shared worker loop, once every consumer and loop-bound client on it is done."""
    worker = getattr(container, "worker_loop", None)
    if isinstance(worker, WorkerLoop):
        await worker.aclose()
        setattr(container, "worker_loop", None)


async def _bind_fleet_state(app_container: Any, logger: logging.Logger) -> FleetRedis:  # noqa: ANN401
    """Open the Redis the model providers' circuit breaker and the stage pause budget live in, and bind it.

    Independent of the retry tracker, which is a Redis wrapper or a PostgreSQL one depending on the state store."""
    await load_install_secret(app_container.config_service())
    # Not the broker's Redis config: with a PostgreSQL broker that is a default, and the fleet must be the same Redis the
    # Extraction and parsing services bind (``fleet_redis_config``).
    fleet, registry = await open_fleet_redis(logger, await fleet_redis_config(app_container.config_service()))
    setattr(app_container, "fleet_redis_registry", registry)
    bind_fleet_redis(fleet)
    # Trial leases are renewed from this (main) loop, so a stall of the worker loop cannot lapse one.
    get_trial_renewer().start()
    logger.info("Fleet breaker and pause budget bound to Redis (namespace %r)", fleet.namespace)
    if uses_pg_state():
        # The state Redis is in-process here (PostgreSQL as KV store and broker): the send budget is this process's own.
        logger.warning(
            "The per-document send cap is kept in this process (REDIS_MODE=postgres): with several indexing replicas "
            "each allows its own 3 sends, and a restart starts every document's budget again"
        )
    return fleet


def _on_worker_loop(worker: WorkerLoop, work: Callable[[], Awaitable[object]]) -> Callable[[], Awaitable[object]]:
    """``work`` run on the shared worker loop, where the stage runtime's clients live, awaited from the caller's loop."""

    async def run() -> object:
        loop = worker.loop
        if loop is None or not loop.is_running():
            return None
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(work(), loop))  # type: ignore[arg-type]

    return run


async def _send_hold_notice(producer: Any, document: dict[str, Any]) -> bool:  # noqa: ANN401
    """Publish a provider hold notice in its own org, so it can be signed (and is not dropped where the envelope is
    enforced), in the shape a signature covers whole."""
    from app.core.org_context import for_org
    from app.services.notification.notification_service import notification_message

    org = document.get("orgId")
    if not org:
        # A hold re-indexed without its org cannot be told to anyone (no consumer delivers it): handled, not retried.
        return True
    key = f"{document.get('type')}-{get_epoch_timestamp_in_ms()}"
    with for_org(org, job="provider_hold_notice"):
        return bool(await producer.send_message(topic=Topic.NOTIFICATION.value, message=notification_message(document, org), key=key))


async def _refresh_stage_slots(slots: list[StageSlots]) -> None:
    """Keep the stage consumers' permits in step with the model windows until cancelled."""
    await asyncio.gather(*(slot.run() for slot in slots))


async def _run_provider_hold_leader(
    fleet: FleetRedis,
    concurrency_manager: IDistributedLeaseManager | None,
    producer: Any,  # noqa: ANN401
    logger: logging.Logger,
    *,
    after_tick: Callable[[], Awaitable[object]] | None = None,
) -> None:
    """Every 10 s, on the replica holding the lease: advance the hold ledger of the model provider keys on hold
    and raise their admin notices (``fleet_hold``)."""
    owner = f"provider_hold:{uuid4().hex}"

    async def send(document: dict[str, Any]) -> bool:
        return await _send_hold_notice(producer, document)

    keeper = HoldKeeper(fleet, FleetBreaker(fleet), sender=send, logger=logger)

    async def is_leader() -> bool:
        if concurrency_manager is None:
            return True
        return await concurrency_manager.try_acquire("provider_hold", owner, 1, TICK_SECONDS * 6)

    await run_hold_leader(keeper, is_leader, logger=logger, after_tick=after_tick)


async def _retry_late_start(start: asyncio.Task, retry: Coroutine[Any, Any, None]) -> None:
    """Wait for a start that outlasted the service's own; ``retry`` when it fails after all."""
    try:
        await asyncio.shield(start)
    except Exception:
        await retry
    finally:
        retry.close()


async def _cancel_startup_tasks(container: IndexingAppContainer) -> None:
    """End what still brings up consumers or runs beside them: none may start once the consumers stop."""
    late = getattr(container, "late_consumer_starts", None)
    await _cancel_tasks(late if isinstance(late, list) else [])
    # Read after those have ended: one that failed meanwhile left its retry here.
    await _cancel_tasks([
        getattr(container, attr, None)
        for attr in ("stage_startup_task", "record_title_startup_task", "priority_startup_task", "provider_hold_task", "llm_window_task")
    ])


async def _cancel_tasks(tasks: Sequence[object]) -> None:
    for task in tasks:
        if isinstance(task, asyncio.Task) and not task.done():
            _ = task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task


async def stop_kafka_consumers(container: IndexingAppContainer, *, close_worker_loop: bool = True) -> None:
    """Stop all Kafka consumers and their associated producers"""

    logger = container.logger()
    await _cancel_startup_tasks(container)
    consumers = getattr(container, 'kafka_consumers', [])
    await _stop_consumers_then_shared_resources(consumers, logger)
    registry = getattr(container, "fleet_redis_registry", None)
    if registry is not None:
        await get_trial_renewer().stop()
        bind_fleet_redis(None)
        with suppress(Exception):
            await registry.aclose()
        setattr(container, "fleet_redis_registry", None)

    # Closed only once every consumer running on it has stopped; the lifespan closes it later,
    # after the clients bound to it.
    if close_worker_loop:
        await _close_worker_loop(container)

    precision_task = getattr(container, "precision_task", None)
    if precision_task is not None:
        precision_task.cancel()

    handler = getattr(container, "record_event_handler", None)
    aclose = getattr(handler, "aclose", None)
    if inspect.iscoroutinefunction(aclose):
        try:
            await aclose()
        except Exception as e:
            logger.error(f"Error closing record event handler: {error_text(e)}")

    # Clear the consumers list
    if hasattr(container, 'kafka_consumers'):
        container.kafka_consumers = []

def _is_reporting_worker(app: FastAPI) -> bool:
    """One worker process reports what is the same for every worker (the vector store's memory, the record status counts): the only one, or the holder of cell 0."""
    if _indexing_worker_count() <= 1:
        return True
    claim = getattr(app.state, "cell_claim", None)
    return claim is not None and claim.index == 0


def _start_vector_memory_guardrail(app: FastAPI, app_container: IndexingAppContainer, logger: logging.Logger) -> None:
    """Report the vector store's search working set against its memory at start and every interval.

    Indexing is where the index grows, so its log is where the warning belongs. The
    reports use their own client on this loop: the consumers' may live on the worker loop.
    """
    from app.services.vector_db.layout_autotune.autotuner import LayoutAutotuner
    from app.services.vector_db.layout_autotune.rebuild_gate import SharedRebuildGate
    from app.services.vector_db.memory_guardrail import (
        check_interval_s,
        run_memory_guardrail,
    )
    from app.services.vector_db.vector_db_provider_factory import (
        VectorDBProviderFactory,
    )

    app.state.vector_memory_task = None
    interval_s = check_interval_s()
    if interval_s is None:
        return
    config_service = app_container.config_service()

    async def make_provider() -> Any:  # noqa: ANN401 - IVectorDBService, imported lazily
        return await VectorDBProviderFactory.create_provider(logger=logger, config_service=config_service)

    app.state.vector_memory_task = spawn_detached(
        run_memory_guardrail(
            make_provider,
            logger=logger,
            store=os.getenv("VECTOR_DB_TYPE", "qdrant").lower().strip() or "qdrant",
            interval_s=interval_s,
            should_run=lambda: _is_reporting_worker(app),
            # Each report moves the layout one step toward the tier QDRANT_MEMORY_LIMIT holds
            # (docs/deployment/vector-storage-autotune.md).
            # The rebuild claim is shared, since every indexing pod runs this.
            observers=(LayoutAutotuner(logger, rebuild_gate=SharedRebuildGate(config_service)),),
        ),
        name="vector-db-memory",
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Lifespan context manager for FastAPI. ``serve_while_starting`` enters it beside the server."""
    try:
        await _start_service(app)
    except asyncio.CancelledError:
        # A stop during the start: leases, cells and clients taken so far are given back.
        await _stop_service(app)
        raise
    try:
        yield
    finally:
        # Also on cancellation: the monitor's task is detached and its watchdog is a thread.
        main_loop_lag_monitor = getattr(app.state, "main_loop_lag_monitor", None)
        if main_loop_lag_monitor is not None:
            main_loop_lag_monitor.stop()
    await _stop_service(app)


async def _start_service(app: FastAPI) -> None:
    mark_process_non_dumpable()
    install_log_redaction()

    service_start.at("stores")
    app_container = await get_initialized_container()
    app.container = app_container
    service_start.at("prepare")
    logger = app.container.logger()
    logger.info("Starting application")

    await configure_envelope(app_container.config_service())

    await plugin_host.start(config_service=app_container.config_service(), logger=logger)

    graph_provider = getattr(app_container, '_graph_provider', None)
    if not graph_provider:
        # Fallback: if not set during initialization, resolve it now
        graph_provider = await app_container.graph_provider()
    app.state.graph_provider = graph_provider

    # Indexing writes stage states and record fields declared by the connector service's schema
    # bootstrap, which may not have run yet (a first start, or an older connector image).
    await _ensure_pipeline_schema(cast(IGraphDBProvider, graph_provider), logger)
    note_deferral_fields_write(logger)
    await _check_redis_eviction_policy(app_container, logger)

    # One governor per process: derives parse/index ceilings from cgroup/CPU
    # limits (falling back to the operator's MAX_CONCURRENT_* when set) and
    # adapts the effective limits within them as load changes. Shared by
    # both indexing consumers below (only one is actually active per broker
    # configuration, but construction is cheap either way).
    governor = ResourceGovernor(
        logger=logger,
        env_parse=messaging_env.env_max_concurrent_parsing,
        env_index=messaging_env.env_max_concurrent_indexing,
        worker_count=_indexing_worker_count(),
        heavy_parse_slots_dir=shared_slots_directory(
            "pipeshub-indexing-heavy-parse-slots"
        ),
        reserve_embedding_cpus=await is_local_cpu_embedding_configured(
            app_container.config_service(), logger
        ),
        # Indexing admits work first in this container, so it alone slows
        # down for code sandbox runs waiting for memory; parsing and Docling
        # would brake the same parse a second time.
        yield_signal=YieldSignal.open_default(role="indexing governor"),
        remote_parse_slots=remote_parse_concurrency(),
        record_sources=_record_sources(messaging_env.env_max_concurrent_indexing),
    )
    app.state.governor = governor
    app_container.resource_governor = governor
    attach_parse_admission_config(app_container.config_service())
    app.state.governor_task = asyncio.create_task(governor.run())
    platform_events.emit("resource_governor.started", service="indexing")
    app.state.record_status_task = None
    # Counted only while something listens (the ops exporter, when it is on).
    if platform_events.has_listeners(record_status_metrics.COUNTED):
        app.state.record_status_task = spawn_detached(
            record_status_metrics.refresh_record_status(
                cast(IGraphDBProvider, graph_provider), logger, lambda: _is_reporting_worker(app),
            ),
            name="record-status-metrics",
        )
    # With several worker processes, each claims a cell index and publishes its stats, so that
    # whichever worker answers /health serves every cell's.
    await _start_cell(app, governor)
    # Both leaf modules run a worker-process OOM-kill (BrokenProcessPool)
    # straight into the governor's fast incident path instead of only the
    # periodic sampler noticing the pressure it already caused.
    set_docling_processor_governor(governor)
    set_pdf_rasterizer_governor(governor)
    # Large text, code and CSV files are parsed in worker processes
    # sized from this governor, so they cannot stall the consumer's loop.
    from app.modules.parsers import parse_pool
    parse_pool.set_resource_governor(governor)

    # This service flips records to COMPLETED, which is when a KB record first
    # becomes searchable — the query service's cached map must be dropped then.
    try:
        from app.services.cache.accessible_records_cache import AccessibleRecordsCache
        from app.services.cache.invalidation_hooks import (
            init_accessible_records_invalidator,
        )
        cache = await AccessibleRecordsCache.create(logger, app_container.config_service())
        app.state.accessible_records_cache = cache
        init_accessible_records_invalidator(logger, cache, graph_provider)
    except Exception as e:
        logger.warning(f"Failed to register accessible-records invalidator: {error_text(e)}")
    # Node re-checks the memory citations of a record once it is indexed (MEM-V2-CIT-3b).
    from app.modules.citation_verifier.indexed_events import (
        install_record_indexed_events,
        lazy_producer,
    )

    install_record_indexed_events(lazy_producer(app_container.config_service(), logger))

    from app.services.permissions.wiring import register_viewer_scope_version

    await register_viewer_scope_version(app_container.config_service(), logger)
    from app.services.permissions.wiring import register_permission_epochs

    await register_permission_epochs(app_container.config_service(), logger)
    from app.services.permissions.wiring import register_scope_generation

    await register_scope_generation(app_container.config_service(), logger)


    # Start all message consumers centrally
    service_start.at("consumers")
    try:
        consumers = await start_kafka_consumers(app_container, governor)
        app_container.kafka_consumers = consumers
        app.state.pipeline_runtime = await _resolve_pipeline_runtime(app_container)
        logger.info("All message consumers started successfully")
    except Exception as e:
        logger.error(f"Failed to start message consumers: {error_text(e)}")
        raise

    service_start.at("background_work")
    # Continuously recover abandoned statuses. Distributed per-record leases
    # protect active handlers; processingStartedAt is the single-instance fallback.
    # Must happen AFTER consumers start: for Neo4j, start_kafka_consumers
    # reconnects the graph driver to the consumer's worker loop, so recovery
    # must run in that same loop to avoid cross-loop Future errors.
    data_store = os.getenv("DATA_STORE", "arangodb").lower()
    worker_loop = None
    if data_store == "neo4j" and consumers:
        record_consumer = consumers[0][1]
        worker_loop = getattr(record_consumer, "worker_loop", None)

    if worker_loop and worker_loop.is_running():
        app.state.recovery_future = asyncio.run_coroutine_threadsafe(
            run_stale_recovery_loop(app_container, graph_provider),
            worker_loop,
        )
        app.state.symbol_unit_kind_future = asyncio.run_coroutine_threadsafe(
            run_symbol_unit_kind_backfill_loop(app_container, graph_provider),
            worker_loop,
        )
        app.state.backfill_future = asyncio.run_coroutine_threadsafe(
            run_vector_membership_backfill_loop(app_container, graph_provider),
            worker_loop,
        )
        app.state.entity_index_future = asyncio.run_coroutine_threadsafe(
            run_entity_index_rebuild_loop(app_container, graph_provider),
            worker_loop,
        )
        app.state.label_repair_future = asyncio.run_coroutine_threadsafe(
            run_record_label_repair_loop(app_container, graph_provider),
            worker_loop,
        )
        app.state.named_entity_sweep_future = asyncio.run_coroutine_threadsafe(
            run_named_entity_sweep_loop(app_container, graph_provider),
            worker_loop,
        )
        app.state.scope_sweep_future = asyncio.run_coroutine_threadsafe(
            run_scope_sweep_loop(app_container, graph_provider, _all_org_ids),
            worker_loop,
        )
        app.state.record_index_projector_future = asyncio.run_coroutine_threadsafe(
            run_record_index_projector_loop(app_container, graph_provider, _all_org_ids),
            worker_loop,
        )
        app.state.property_sweep_future = asyncio.run_coroutine_threadsafe(
            run_property_projection_sweep_loop(app_container, graph_provider, _all_org_ids),
            worker_loop,
        )
    else:
        app.state.recovery_task = spawn_detached(
            run_stale_recovery_loop(app_container, graph_provider)
        )
        app.state.backfill_task = spawn_detached(
            run_vector_membership_backfill_loop(app_container, graph_provider)
        )
        app.state.symbol_unit_kind_task = spawn_detached(
            run_symbol_unit_kind_backfill_loop(app_container, graph_provider)
        )
        app.state.entity_index_task = spawn_detached(
            run_entity_index_rebuild_loop(app_container, graph_provider)
        )
        app.state.label_repair_task = spawn_detached(
            run_record_label_repair_loop(app_container, graph_provider)
        )
        app.state.named_entity_sweep_task = spawn_detached(
            run_named_entity_sweep_loop(app_container, graph_provider)
        )
        app.state.scope_sweep_task = spawn_detached(
            run_scope_sweep_loop(app_container, graph_provider, _all_org_ids)
        )
        app.state.record_index_projector_task = spawn_detached(
            run_record_index_projector_loop(app_container, graph_provider, _all_org_ids)
        )
        app.state.property_sweep_task = spawn_detached(
            run_property_projection_sweep_loop(app_container, graph_provider, _all_org_ids)
        )

    app.state.pdf_page_limit_audit_task = spawn_detached(run_pdf_page_limit_audit_once(app_container, graph_provider))
    _start_vector_memory_guardrail(app, app_container, logger)

    # On every store, not only Neo4j: on the loop records are indexed on, beside the
    # consumers whose slot use (process-wide, see LLMGateway) it yields to. The class-units
    # backfill too: it embeds through their VectorStore, whose clients belong to that loop.
    completion_loop = record_consumer_loop(consumers)
    if completion_loop is not None:
        app.state.named_entity_completion_future = asyncio.run_coroutine_threadsafe(
            run_named_entity_completion_loop(app_container, graph_provider),
            completion_loop,
        )
        app.state.class_units_future = asyncio.run_coroutine_threadsafe(
            run_class_units_backfill(app_container, graph_provider, _all_org_ids),
            completion_loop,
        )
    else:
        app.state.named_entity_completion_task = spawn_detached(
            run_named_entity_completion_loop(app_container, graph_provider)
        )
        app.state.class_units_task = spawn_detached(
            run_class_units_backfill(app_container, graph_provider, _all_org_ids)
        )

    # What start-up built lives as long as the process: no gen-2 collection walks it again. Each walk held the GIL for
    # about half a second, and a burst of records triggers several.
    _ = freeze_startup_heap(HarnessLog(logger))

    # The governor, /health, the broker reads and acks and, off Neo4j, the background loops share this loop. A stall
    # warns and logs its stack as on the worker loop (the INDEXING_LOOP_* settings), and the vector store's slow-call
    # signal takes it off a call's time.
    main_loop_lag_monitor = loop_lag_monitor_from_env(logger, "indexing-main")
    app.state.main_loop_lag_monitor = main_loop_lag_monitor
    if main_loop_lag_monitor is not None:
        main_loop_lag_monitor.start()


async def _stop_service(app: FastAPI) -> None:
    """Undo ``_start_service``, whole or as far as it had come."""
    app_container = getattr(app, "container", None)
    if app_container is None:
        return
    logger = app_container.logger()
    logger.info("Shutting down application")
    await plugin_host.stop()  # a plug-in's failure is logged there; a shutdown-timeout cancellation propagates

    vector_memory_task = getattr(app.state, "vector_memory_task", None)
    if vector_memory_task:
        vector_memory_task.cancel()
        try:
            await vector_memory_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during vector memory guardrail shutdown: {error_text(e)}")

    record_status_task = getattr(app.state, "record_status_task", None)
    if record_status_task:
        record_status_task.cancel()
        try:
            await record_status_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            error_class.log_failure(logger, "indexing.status_counts.stop_failed", e, include_error_text=False)

    # Cancel background recovery if it's still running.
    recovery_task = getattr(app.state, "recovery_task", None)
    if recovery_task:
        if not recovery_task.done():
            recovery_task.cancel()
        try:
            await recovery_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during recovery task shutdown: {error_text(e)}")

    recovery_future = getattr(app.state, "recovery_future", None)
    if recovery_future:
        if not recovery_future.done():
            recovery_future.cancel()
        try:
            await asyncio.wrap_future(recovery_future)
        except (asyncio.CancelledError, RuntimeError):
            pass
        except Exception as e:
            logger.error(f"Error during recovery future shutdown: {error_text(e)}")

    scope_sweep_task = getattr(app.state, "scope_sweep_task", None)
    if scope_sweep_task:
        if not scope_sweep_task.done():
            scope_sweep_task.cancel()
        try:
            await scope_sweep_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during scope sweep shutdown: {error_text(e)}")

    scope_sweep_future = getattr(app.state, "scope_sweep_future", None)
    if scope_sweep_future:
        if not scope_sweep_future.done():
            scope_sweep_future.cancel()
        try:
            await asyncio.wrap_future(scope_sweep_future)
        except (asyncio.CancelledError, RuntimeError):
            pass
        except Exception as e:
            logger.error(f"Error during scope sweep future shutdown: {error_text(e)}")

    projector_task = getattr(app.state, "record_index_projector_task", None)
    if projector_task:
        if not projector_task.done():
            projector_task.cancel()
        try:
            await projector_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during record index projector shutdown: {type(e).__name__}")

    projector_future = getattr(app.state, "record_index_projector_future", None)
    if projector_future:
        if not projector_future.done():
            projector_future.cancel()
        try:
            await asyncio.wrap_future(projector_future)
        except (asyncio.CancelledError, RuntimeError):
            pass
        except Exception as e:
            logger.error(f"Error during record index projector future shutdown: {type(e).__name__}")

    backfill_task = getattr(app.state, "backfill_task", None)
    if backfill_task:
        if not backfill_task.done():
            backfill_task.cancel()
        try:
            await backfill_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during vector membership backfill shutdown: {error_text(e)}")

    backfill_future = getattr(app.state, "backfill_future", None)
    if backfill_future:
        if not backfill_future.done():
            backfill_future.cancel()
        try:
            await asyncio.wrap_future(backfill_future)
        except (asyncio.CancelledError, RuntimeError):
            pass
        except Exception as e:
            logger.error(f"Error during vector membership backfill future shutdown: {error_text(e)}")

    symbol_unit_kind_task = getattr(app.state, "symbol_unit_kind_task", None)
    if symbol_unit_kind_task:
        if not symbol_unit_kind_task.done():
            symbol_unit_kind_task.cancel()
        try:
            await symbol_unit_kind_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            error_class.log_failure(logger, "index.symbol_unit_kind_backfill_task_shutdown_failed", e, include_error_text=False)

    symbol_unit_kind_future = getattr(app.state, "symbol_unit_kind_future", None)
    if symbol_unit_kind_future:
        if not symbol_unit_kind_future.done():
            symbol_unit_kind_future.cancel()
        try:
            await asyncio.wrap_future(symbol_unit_kind_future)
        except (asyncio.CancelledError, RuntimeError):
            pass
        except Exception as e:
            error_class.log_failure(logger, "index.symbol_unit_kind_backfill_future_shutdown_failed", e, include_error_text=False)

    class_units_task = getattr(app.state, "class_units_task", None)
    if class_units_task:
        if not class_units_task.done():
            class_units_task.cancel()
        try:
            await class_units_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during class units backfill shutdown: {error_text(e)}")

    class_units_future = getattr(app.state, "class_units_future", None)
    if class_units_future:
        if not class_units_future.done():
            class_units_future.cancel()
        try:
            await asyncio.wrap_future(class_units_future)
        except (asyncio.CancelledError, RuntimeError):
            pass
        except Exception as e:
            logger.error(f"Error during class units backfill future shutdown: {error_text(e)}")

    entity_index_task = getattr(app.state, "entity_index_task", None)
    if entity_index_task:
        if not entity_index_task.done():
            entity_index_task.cancel()
        try:
            await entity_index_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during entity index rebuild shutdown: {error_text(e)}")

    entity_index_future = getattr(app.state, "entity_index_future", None)
    if entity_index_future:
        if not entity_index_future.done():
            entity_index_future.cancel()
        try:
            await asyncio.wrap_future(entity_index_future)
        except (asyncio.CancelledError, RuntimeError):
            pass
        except Exception as e:
            logger.error(f"Error during entity index rebuild future shutdown: {error_text(e)}")

    label_repair_task = getattr(app.state, "label_repair_task", None)
    if label_repair_task:
        if not label_repair_task.done():
            label_repair_task.cancel()
        try:
            await label_repair_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during record label repair shutdown: {error_text(e)}")

    label_repair_future = getattr(app.state, "label_repair_future", None)
    if label_repair_future:
        if not label_repair_future.done():
            label_repair_future.cancel()
        try:
            await asyncio.wrap_future(label_repair_future)
        except (asyncio.CancelledError, RuntimeError):
            pass
        except Exception as e:
            logger.error(f"Error during record label repair future shutdown: {error_text(e)}")

    sweep_task = getattr(app.state, "named_entity_sweep_task", None)
    if sweep_task:
        if not sweep_task.done():
            sweep_task.cancel()
        try:
            await sweep_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during named entity sweep shutdown: {error_text(e)}")

    sweep_future = getattr(app.state, "named_entity_sweep_future", None)
    if sweep_future:
        if not sweep_future.done():
            sweep_future.cancel()
        try:
            await asyncio.wrap_future(sweep_future)
        except (asyncio.CancelledError, RuntimeError):
            pass
        except Exception as e:
            logger.error(f"Error during named entity sweep future shutdown: {error_text(e)}")

    property_task = getattr(app.state, "property_sweep_task", None)
    if property_task:
        if not property_task.done():
            property_task.cancel()
        try:
            await property_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during property projection sweep shutdown: {error_text(e)}")

    property_future = getattr(app.state, "property_sweep_future", None)
    if property_future:
        if not property_future.done():
            property_future.cancel()
        try:
            await asyncio.wrap_future(property_future)
        except (asyncio.CancelledError, RuntimeError):
            pass
        except Exception as e:
            logger.error(f"Error during property projection sweep future shutdown: {error_text(e)}")

    completion_task = getattr(app.state, "named_entity_completion_task", None)
    if completion_task:
        if not completion_task.done():
            completion_task.cancel()
        try:
            await completion_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during named entity completion shutdown: {error_text(e)}")

    completion_future = getattr(app.state, "named_entity_completion_future", None)
    if completion_future:
        if not completion_future.done():
            completion_future.cancel()
        try:
            await asyncio.wrap_future(completion_future)
        except (asyncio.CancelledError, RuntimeError):
            pass
        except Exception as e:
            logger.error(f"Error during named entity completion future shutdown: {error_text(e)}")

    # Stop message consumers; the worker loop stays up for the clients bound to it, closed below.
    try:
        await stop_kafka_consumers(app_container, close_worker_loop=False)
    except Exception as e:
        logger.error(f"Error during application shutdown: {error_text(e)}")

    # The parse pool before the governor closes: its workers hold leases and
    # tokens of the governor's lane budget.
    try:
        from app.modules.parsers import parse_pool
        # Cleared first, or the next submit in this process starts a new pool.
        parse_pool.set_resource_governor(None)
        if parse_pool.shutdown_parse_pool():
            logger.info("Parse worker pool shut down")
    except Exception as e:
        logger.error(f"Error shutting down parse worker pool: {error_text(e)}")
    try:
        from app.modules.parsers.pdf.table_hybrid_flow import shutdown_shadow
        await shutdown_shadow()
    except Exception as e:
        logger.error(f"Error stopping the table shadow run: {e}")
    try:
        from app.modules.parsers.pdf.docling_processor import shutdown_docling_pool
        shutdown_docling_pool()
    except Exception as e:
        logger.error(f"Error shutting down the Docling executor: {error_text(e)}")

    # Stop the resource governor's sample loop after consumers (which hold
    # its gates) have drained, so nothing races a limit change mid-shutdown.
    governor: ResourceGovernor | None = getattr(app.state, "governor", None)
    governor_task = getattr(app.state, "governor_task", None)
    if governor is not None and governor_task is not None:
        governor.stop()
        _stop_cell(app)
        governor_task.cancel()
        try:
            await governor_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error during resource governor shutdown: {error_text(e)}")
        governor.close()
        platform_events.emit("resource_governor.stopped", service="indexing")

    try:
        accessible_records_cache = getattr(app.state, "accessible_records_cache", None)
        if accessible_records_cache is not None:
            await accessible_records_cache.close()
            logger.info("Accessible-records cache closed")
    except Exception as e:
        logger.error(f"Error closing accessible-records cache: {error_text(e)}")

    try:
        from app.services.permissions.wiring import stop_scope_generation_follower

        await stop_scope_generation_follower()
    except Exception as e:
        error_class.log_failure(logger, "scope_generation.follower_stop_failed", e, include_error_text=False)

    # Close configuration service (stops Redis Pub/Sub subscription)
    try:
        config_service = app_container.config_service()
        await config_service.close()
    except Exception as e:
        logger.error(f"Error closing configuration service: {error_text(e)}")

    # After the clients bound to it (the accessible-records cache's, above): LoopLocal can
    # close a resource only on a loop that is still running.
    try:
        await _close_worker_loop(app_container)
    except Exception as e:
        logger.error(f"Error closing the shared worker loop: {error_text(e)}")

    try:
        from app.modules.parsers.pdf.pdf_rasterizer import shutdown_pdf_raster_pool
        if shutdown_pdf_raster_pool():
            logger.info("PDF rasterization process pool shut down")
    except Exception as e:
        logger.error(f"Error shutting down PDF rasterization pool: {error_text(e)}")


def _boot_store(app: FastAPI) -> object | None:
    container = getattr(app, "container", None)
    return container.key_value_store() if container is not None else None


service_start = ServiceStart("indexing")

app = FastAPI(
    lifespan=boot_guard("indexing", lifespan, _boot_store, logging.getLogger("indexing.boot")),
    title="Vector Search API",
    description="API for semantic search and document retrieval with message consumer",
    version="1.0.0",
    exception_handlers={RequestValidationError: input_free_422},
)
configure_app(app, "indexing")

# Trace context and the request line.
install_request_logging(app)
# Plug-ins (app.plugins_manifest) add their request middleware here; started and stopped in lifespan.
plugin_host = load_plugins("indexing_service")
plugin_host.install(app)
# Last, so outermost: before the start is done no route or middleware has what it needs, nor has an extension's or a
# router's own lifespan, which run inside this one.
app.router.lifespan_context = serve_while_starting(
    app.router.lifespan_context, service_start, logging.getLogger("indexing.boot"),
)
app.add_middleware(StartGate, start=service_start)


@app.get("/health")
async def health_check(request: Request) -> JSONResponse:
    """Whether the indexing service serves. While it starts, ``StartGate`` answers 503 ``starting`` in its place, and
    ``/health/live`` says only that the process answers."""
    try:
        governor: ResourceGovernor | None = getattr(
            request.app.state, "governor", None
        )
        content: dict[str, Any] = {
            "status": "healthy",
            "timestamp": get_epoch_timestamp_in_ms(),
        }
        if governor is not None:
            try:
                content["resource_governor"] = await run_for_health(governor.stats)
            except Exception as stats_error:
                # Observability failure must not fail the liveness probe —
                # the service itself is still healthy.
                container.logger().warning("Resource governor stats failed: %s", error_text(stats_error))
                content["resource_governor"] = {"error": "unavailable"}
        from app.modules.parse_engine import wiring as parse_wiring

        content["spool"] = spool_status()

        if parse_wiring.classes_enabled():
            # Per cost class: how many wait, how many run, how long the oldest waiter has waited.
            content["parseEngine"] = parse_wiring.parse_engine_stats()
        # Per-tier dispatch admission: a heavy tier pinned at its ceiling with
        # light idle is attachments queueing on heavy parse, which is fine as
        # long as light keeps moving; both pinned means the node is full.
        dispatch: dict[str, Any] = {}
        admission: dict[str, Any] = {}
        loop_lag: dict[str, Any] = {}
        for entry in getattr(container, "kafka_consumers", None) or []:
            consumer = entry[1] if len(entry) > 1 else None
            # Late wake-ups on the worker loop: every record on it was stalled
            # that long, which reads as slow I/O everywhere else.
            lag_monitor = getattr(consumer, "loop_lag_monitor", None)
            if isinstance(lag_monitor, LoopLagMonitor):
                loop_lag[str(entry[0])] = lag_monitor.stats()
            explain = getattr(consumer, "admission_explain", None)
            if callable(explain):
                try:
                    admission[str(entry[0])] = explain()
                except Exception as stats_error:
                    container.logger().warning("Admission stats failed for %s: %s", entry[0], error_text(stats_error))
                    admission[str(entry[0])] = {"error": "unavailable"}
            stats = getattr(consumer, "dispatch_stats", None)
            if not callable(stats):
                continue
            try:
                dispatch[str(entry[0])] = stats()
            except Exception as stats_error:
                container.logger().warning("Dispatch stats failed for %s: %s", entry[0], error_text(stats_error))
                dispatch[str(entry[0])] = {"error": "unavailable"}
        if dispatch:
            content["dispatch"] = dispatch
        if admission:
            content["admission"] = admission
        # Services whose circuit breaker is open or half open in this process.
        try:
            content["openCircuits"] = open_circuits()
        except Exception as circuits_error:
            container.logger().warning("Open circuit listing failed: %s", error_text(circuits_error))
            content["openCircuits"] = {"error": "unavailable"}
        worker = getattr(container, "worker_loop", None)
        worker_lag = getattr(worker, "lag_monitor", None) if isinstance(worker, WorkerLoop) else None
        if not loop_lag and isinstance(worker_lag, LoopLagMonitor):
            # The PostgreSQL broker's consumers do not expose the shared loop's monitor; it is the same loop.
            loop_lag["record"] = worker_lag.stats()
        if loop_lag:
            content["worker_loop_lag"] = loop_lag
        main_loop_lag = getattr(request.app.state, "main_loop_lag_monitor", None)
        if isinstance(main_loop_lag, LoopLagMonitor):
            content["main_loop_lag"] = main_loop_lag.stats()
        from app.modules.indexing.replay_set import eviction_policy_warning

        if (eviction_warning := eviction_policy_warning()) is not None:
            content["redis"] = {"evictionPolicyWarning": eviction_warning}
        # Where graph time goes in this process: per statement, server vs pool vs client.
        content["graph_calls"] = graph_call_metrics.snapshot()
        # The gateway's cap: its use, wait and hold time, rate-limit retries.
        content["indexing_llm"] = indexing_llm_stats()
        # Which connector is on which Redis Streams lane, from the last lane
        # upkeep this replica ran (the one holding the recovery lock).
        lane_report = last_lane_report(Topic.RECORD_EVENTS.value)
        if lane_report is not None:
            content["lanes"] = lane_report.as_dict()
        runtime: PipelineRuntime | None = getattr(request.app.state, "pipeline_runtime", None)
        if runtime is not None:
            try:
                content["stages"] = runtime.stats()
            except Exception as stats_error:
                container.logger().warning("Pipeline stage stats failed: %s", error_text(stats_error))
                content["stages"] = {"error": "unavailable"}
        try:
            content["llm_gateway"] = get_llm_gateway().stats()
            content["llm_wire_hooks"] = wire_hook_status()
        except Exception as stats_error:
            container.logger().warning("LLM gateway stats failed: %s", error_text(stats_error))
            content["llm_gateway"] = {"error": "unavailable"}
        failure = worker.failure if isinstance(worker, WorkerLoop) else None
        if failure is not None:
            # Its consumers stopped themselves; nothing on this node indexes until the process
            # restarts. The type only: the traceback is in the CRITICAL log line.
            content["status"] = "unhealthy"
            content["worker_loop_failure"] = type(failure).__name__
        cell_claim = getattr(request.app.state, "cell_claim", None)
        cells_unhealthy = False
        if isinstance(cell_claim, CellClaim):
            # Every cell's stats file, whichever worker answers; one stale or dead cell is a 503.
            merged = read_cells(cell_claim.directory, _indexing_worker_count())
            content["cells"] = merged.as_dict()
            if not merged.healthy:
                cells_unhealthy = True
                content["status"] = "unhealthy"
        return JSONResponse(
            status_code=503 if failure is not None or cells_unhealthy else 200,
            content=content,
        )
    except Exception:
        container.logger().exception("Health check failed")
        return JSONResponse(
            status_code=500,
            content={
                "status": "unhealthy",
                "error": "Health check failed",
                "timestamp": get_epoch_timestamp_in_ms(),
            },
        )


def run(host: str | None = None, port: int | None = None, workers: int | None = None, *, reload: bool = True) -> None:
    """Run the application"""
    host = host or bind_host()
    port = port if port is not None else bind_port(8091)
    import warnings
    workers = workers or indexing_worker_count()
    if reload and workers > 1:
        warnings.warn(
            "INDEXING_UVICORN_WORKERS>1 is not compatible with reload=True; falling back to 1 worker.",
            RuntimeWarning,
            stacklevel=2,
        )
        workers = 1
    uvicorn.run(
        "app.indexing_main:app",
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
