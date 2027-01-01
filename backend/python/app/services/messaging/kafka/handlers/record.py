import asyncio
import contextlib
import logging
import math
import os
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from logging import Logger
from typing import TYPE_CHECKING, Any, TypeVar

import aiohttp  # type: ignore
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app import platform_events
from app.config import file_types
from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    CollectionNames,
    Connectors,
    EventTypes,
    OriginTypes,
    ProgressStatus,
    RecordTypes,
)
from app.config.constants.http_status_code import HttpStatusCode
from app.config.constants.service import (
    DefaultEndpoints,
    TokenScopes,
    config_node_constants,
)
from app.config.file_types import Route
from app.connectors.core.base.data_processor.indexing_off_deindex import (
    manual_indexing_on,
)
from app.connectors.core.base.data_processor.storage_cleanup import StorageCleanupHelper
from app.connectors.services.conversation_redaction_intents import (
    record_redaction_intent,
)
from app.connectors.services.entity_cleanup_intents import (
    clear_pending_entity_cleanup,
    read_pending_entity_cleanup,
)
from app.connectors.services.owed_files import settle_owed_files
from app.connectors.services.vector_cleanup_events import (
    STORED_DOCUMENTS_REASON_ABANDONED_UPLOAD,
    STORED_DOCUMENTS_REASON_UPLOAD_ABANDONED,
    STORED_DOCUMENTS_RECHECK_ANY_LINK,
)
from app.core.org_context import (
    MissingOrgContext,
    current_or_system,
    current_org_id,
    for_org,
    system,
)
from app.core.org_context import peek as peek_org_context
from app.events.events import EventProcessor
from app.exceptions.indexing_exceptions import (
    DependencyUnavailableTooLongError,
    IndexingError,
    ProcessingError,
    ProviderRateLimitedTooLongError,
)
from app.models.blocks import BlocksContainer, SemanticMetadata
from app.models.entities import EntityType, is_fields_only, is_judged_by_name
from app.models.record_convert import convert_record_dict_to_record, stamp_parse_outcome
from app.modules.authz.chat_content_access import is_chat_content
from app.modules.code_graph import deleted_files, edge_build_trigger
from app.modules.code_graph import enabled as code_graph_switch
from app.modules.code_graph.build_state import (
    BuildStateStore,
    claimed_build_already_ran,
    request_is_stale,
)
from app.modules.indexing import (
    keep_old_copy,
    refresh_intent,
    replay_set,
    run_copy,
)
from app.modules.indexing.connector_off_events import (
    HELD_FOR_DELETE_DELAY_S,
    SAME_BYTES_GIVE_UP_LABEL,
    ConnectorState,
    RecordHeldForDelete,
    RecordOnHold,
    SameBytesSkipPending,
    already_indexed,
    auto_indexing_turned_off,
    begin_run_revision,
    connector_gated_event,
    connector_state,
    failed_checksum,
    gating_connector_id,
    indexing_stopped,
    note_run_checksum,
    replay_candidate,
    replayed_delivery,
)
from app.modules.indexing.connector_off_events import (
    resuming_enrichment as record_resuming_enrichment,
)
from app.modules.indexing.conversation_redaction import redact_record_text
from app.modules.indexing.copy_checksum import (
    SENT_BY_A_REBUILD,
    compared_state,
    may_finish_on,
)
from app.modules.indexing.deleted_org import org_deleted
from app.modules.indexing.duplicate_reconcile import (
    RECONCILE_INLINE_LIMIT_S,
    RECONCILE_SLICE_S,
    DuplicateReconciler,
    OwnPromotion,
    clear_pending_reconcile,
    read_reconcile_token,
    rearm_failed_reconcile,
)
from app.modules.indexing.embed_resume import chain_end_fields, end_attempt
from app.modules.indexing.parse_now_marker import (
    PARSE_NOW_REV,
    PARSE_NOW_STATUS,
    ParseNowRun,
    ParseNowStatus,
    begin_run,
    current_run,
    end_run,
    marker_fields,
    shape_status_write,
    store_only_active,
)
from app.modules.indexing.rate_limit_deferral import (
    DEFERRED_UNTIL_FIELD,
    RATE_LIMITED_SINCE_MS_FIELD,
    ConnectorPauseGate,
    cleared_deferral,
    connector_pause_requested,
    deferral_updates,
    handback_delay_s,
    handback_wait_ms,
    is_deferred,
    plan_deferral,
    provider_rate_limit_wait,
    provider_refusal_wait,
    rate_limit_retry_after,
    set_aside_updates,
    source_settling,
)
from app.modules.indexing.record_diagnostics import REBUILD_CLAIM, WriteKind
from app.modules.indexing.record_diagnostics import reference as run_reference
from app.modules.indexing.record_republish import record_event as rebuilt_record_event
from app.modules.indexing.replaced_content import (
    clean_up_replaced_copy,
    follows_its_content,
    names_another_text,
    remove_from_search,
    write_end,
)
from app.modules.indexing.taxonomy_cleanup import delete_unreached_taxonomy_points
from app.modules.parsers.text.source_text import is_repository_connector
from app.modules.pipeline import parser_identity
from app.modules.pipeline.duplicates import (
    QueuedCopiesNotReleasedError,
    ReleaseSteps,
    ReleaseTrigger,
    release_queued_copies,
)
from app.modules.pipeline.parse_now import (
    ELIGIBLE_STATUSES as PARSE_NOW_ELIGIBLE_STATUSES,
)
from app.modules.pipeline.parse_now import (
    is_folder_record,
    terminal_marker_status,
)
from app.modules.transformers.transformer import (
    POINTS_ONLY,
    UNCHANGED_SINCE,
    TransformContext,
)
from app.services.cache.invalidation_hooks import notify_record_indexed  # noqa: F401 - the record handler's tests patch it here
from app.services.graph_db.common.record_visibility import (
    is_live_record,
    is_searchable_record,
)
from app.services.graph_db.common.utils import record_incarnation_write
from app.services.graph_db.conditions import EQ, IS_NULL, NULL_OR_EQ, Cond, holds
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_PENDING_FIELD,  # noqa: F401 - imported from here by the record handler's tests
)
from app.services.messaging import record_budget
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    StreamMessage,
    Topic,
    messaging_env,
)
from app.services.messaging.consumer_concurrency import (
    NOT_ADMITTED,
    RequeueWithoutAttempt,
    admission_wait_in,
)
from app.services.messaging.dependency_outage import (
    LONG_WAIT_WARNING_S,
    OUTAGE_DEPENDENCY_FIELD,
    OUTAGE_SINCE_FIELD,
    DependencyUnavailableRequeue,
)
from app.services.messaging.download_stall import DownloadStalledRequeue
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
    is_budget_refusal,
    is_record_deleted,
)
from app.services.messaging.interface.producer import IMessagingProducer
from app.services.messaging.kafka.handlers.entity import BaseEventService
from app.services.messaging.precision_check import active_verdict
from app.services.messaging.precision_flip import PrecisionFlip, precision_flip_in
from app.services.messaging.provider_rate_limit import (
    ProviderRateLimitRequeue,
    ProviderRefusalRequeue,
)
from app.services.messaging.rebuild_handback import (
    NOT_RECORDED_LABEL,
    SAVED_MEANWHILE_LABEL,
    RecordSavedMeanwhile,
)
from app.services.messaging.spool_requeue import SpoolFullRequeue
from app.services.messaging.work_hold import held_delay_s, work_held
from app.services.paid_cache import access as paid_cache_access
from app.services.paid_cache import repurge_window
from app.services.paid_cache import run as paid_cache_run
from app.services.paid_cache.cache import RefreshPurgeInProgress
from app.services.paid_cache.orphan import (
    DeliveryGuard,
    ProbeResult,
    RecordGone,
    RecordHandBack,
    bind_guard,
    is_record_gone,
    orphan_check_enabled,
)
from app.services.paid_cache.refresh_handback import RefreshPurgeHeld
from app.services.paid_cache.repurge import ORG_SCOPE, schedule_next_hop
from app.services.paid_cache.repurge import schedule_repurge as schedule_paid_repurge
from app.services.parsing.outage import dependency_outage
from app.services.redis.advisory import (
    ADVISORY_OPTIONS,
    ADVISORY_SETUP_TIMEOUT_SECONDS,
    Outage,
    RedisAdvisoryDown,
)
from app.services.vector_db.membership import (
    EMPTY_CONFIRM_DELAY_SECONDS,
    mark_scope_stale,
)
from app.services.vector_db.rebuild_state import (
    PHASE_CHECKED,
    PHASE_FAILED,
    PHASE_READY,
    mark_cleanup_phase,
    redis_from_config_service,
)
from app.services.vector_db.strategy import DeleteContext, RecordContext
from app.services.vector_db.strategy_resolver import (
    reset_strategy_cache,
    resolve_persisted_strategy_name,
)
from app.utils.api_call import (
    ApiCallError,
    ApiCallTimedOut,
    ResponseTooLargeError,
    make_api_call,
)
from app.utils.error_class import error_text, log_failure, quotes_content
from app.utils.http_client_events import aiohttp_tracing
from app.utils.indexing_timing import current_timeline, note, stage
from app.utils.jwt import generate_jwt
from app.utils.logging_fields import log_event
from app.utils.loop_bridge import run_on_loop
from app.utils.spool import (
    REQUEUE_DELAY_S,
    BodySink,
    SpoolBodyTooLarge,
    SpoolFull,
    SpoolHandle,
)
from app.utils.table_row_memory import end_previous_rows
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import (
    CONNECTOR_OFF,
    CONNECTOR_REMOVED,
    ENRICHMENT_FAILED,
    ENRICHMENT_STOPPED_CONNECTOR_OFF,
    ENRICHMENT_STOPPED_CONNECTOR_REMOVED,
    FIELDS_ONLY_NOTHING_TO_INDEX,
    FOLDER_NOTHING_TO_INDEX,
    GENERATED_SYMBOLS_ONLY,
    RETRIES_EXHAUSTED,
    SERVER_TOO_BUSY,
    SOURCE_FILE_TOO_LARGE,
    STORED_CONTENT_DAMAGED,
    STORED_CONTENT_MISSING,
    duplicate_failed,
    duplicate_password_protected,
    file_too_large_to_read,
    is_password_protected,
    rate_limited_gave_up,
    rate_limited_will_retry,
    retry_reason,
    source_settling_gave_up,
    source_settling_will_retry,
    to_user_reason,
    too_large_refusal,
    unsupported_file_type,
)

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from app.modules.pipeline.leases import RecordLeases

RECONCILE_ATTEMPTS = 2
RECONCILE_RETRY_DELAY_SECONDS = 1.0
COPY_READS_AT_ONCE = 16


async def _no_copies(_record_id: str, _virtual_record_id: str | None) -> bool:
    """The index-end release never looks for first-use copies: only the classify end does."""
    return False


async def _never_armed(_record_id: str) -> None:
    return None


def _seconds_from_env(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, str(default))))
    except ValueError:
        return default


# Stored-file removals that are not part of a delete: a file a record lists is kept, never retried.
_KEEP_LISTED_REASONS = frozenset({
    STORED_DOCUMENTS_REASON_UPLOAD_ABANDONED,
    STORED_DOCUMENTS_REASON_ABANDONED_UPLOAD,
})
# Records whose statuses a parse-now must leave as they are: it stores the content and does not index.
_STORE_ONLY_STATUSES = frozenset({ProgressStatus.AUTO_INDEX_OFF.value})
# A connector record's events that are held while its connector is being deleted: every one that
# indexes, re-runs stages or rebuilds vectors, vectorDbOnly included.
_HELD_FOR_DELETE_EVENTS = frozenset({
    EventTypes.NEW_RECORD.value,
    EventTypes.UPDATE_RECORD.value,
    EventTypes.REINDEX_RECORD.value,
})

# The flags of an event that ask for no other work than a plain re-send does: what the record is, whether its outcome is
# reported, and the consumer's own mark. Any other flag, also one added later, is taken as a request a re-send would lose.
_FLAGS_OF_PLAIN_EVENTS = frozenset({"isFile", "recordEvents", "is_final_failure"})


def _event_org(record: dict, payload: dict) -> str | None:
    """The org the event names, when it is the record's own; else None."""
    org_id = payload.get("orgId")
    return org_id if org_id and record.get("orgId") == org_id else None


#: The events that run a whole record: a Force reindex request applies to these and to nothing else (not a stage
#: re-run, a vector rebuild, a parse-now, a delete).
_FULL_RECORD_EVENTS = frozenset({
    EventTypes.NEW_RECORD.value,
    EventTypes.UPDATE_RECORD.value,
    EventTypes.REINDEX_RECORD.value,
})
_INTENT_PAYLOAD_KEYS = (
    "forceReindex", "refreshPaidOutputs", refresh_intent.PAYLOAD_ID_KEY, refresh_intent.FROM_INTENT_KEY, refresh_intent.ADOPTED_KEY,
)


class RefreshRun:
    """What a delivery knows of the Force reindex request it serves (see ``refresh_intent``).

    ``seen`` is the request the record held when the run started: the run clears exactly that one when it ends, so a
    request made while it ran survives. ``intent_id`` names the refresh the run is, when it is one (it keys the purge and
    the paid results). ``superseded`` are the ids of requests this run took over (a retry of an older refresh that met a
    newer request runs as the newer one and marks both done). ``adopted`` says the event was a plain one that the record's
    request turned into a refresh.
    """

    __slots__ = ("adopted", "id_at_start", "intent_id", "refresh", "seen", "superseded")

    def __init__(
        self, *, seen: str | None, intent_id: str | None, refresh: bool,
        superseded: tuple[str, ...] = (), adopted: bool = False, id_at_start: str | None = None,
    ) -> None:
        #: The id of the request the record held when the run began, expired or not (None for none): a request with another id was made
        #: while the run was in progress. Identity, never a comparison of the walk host's time with this host's.
        self.id_at_start = id_at_start
        self.seen = seen
        self.intent_id = intent_id
        self.refresh = refresh
        self.superseded = superseded
        self.adopted = adopted


def is_parse_now(event_type: str | None, payload: dict) -> bool:
    """Whether the event asks for the record's content to be parsed and stored now (see parse_now_marker)."""
    return (
        event_type == EventTypes.REINDEX_RECORD.value
        and payload.get("parseNow") is True
        and not payload.get("vectorDbOnly")
    )


def stored_documents_retry_delay_seconds(reschedules: int) -> float:
    """Delay before a rescheduled deleteStoredDocuments is picked up again: 15s doubling to 5 min."""
    base = _seconds_from_env("STORED_DOCUMENTS_RETRY_DELAY_SECONDS", 15.0)
    return min(300.0, base * (2 ** min(reschedules, 10)))


# A message whose files are saved as owed goes round in the queue this often (about 13 minutes); then the storage-release
# loop sends new ones. Without the limit, each of those would go round for as long as storage is down.
_OWED_QUEUE_RETRIES = 6


def stored_documents_give_up_seconds() -> float:
    """How long after the delete was scheduled a file a record still lists keeps being retried.

    Files storage could not remove are retried without a limit.
    """
    return _seconds_from_env("STORED_DOCUMENTS_GIVE_UP_SECONDS", 24 * 3600.0)


_PARSE_NOW_NO_ACCESS = "the requesting user cannot access the record"


_DISABLED_TYPES_TTL_SECONDS = 60.0


#: How long the broker holds a refresh event handed back because another delivery is purging.
REFRESH_HANDBACK_DELAY_S = 30.0

# What a record shows while the membership sync of its update waits for its repair.
MEMBERSHIP_SYNC_PENDING = "Access scope update pending: the vector store could not be updated; a background sync is queued"


#: Added to the reason of a record whose Force reindex failed on every attempt: that run removes the record's earlier
#: index before it indexes again, so the record may have no vectors until a reindex succeeds.
FORCE_REINDEX_FAILED_NOTE = (
    "This was a Force reindex, which removes the record's earlier index before it indexes again: "
    "the record may not be searchable until a reindex succeeds."
)


def with_force_reindex_note(reason: str | None, payload: dict | None) -> str | None:
    """``reason`` for a record, with the Force reindex note when the failed event was a user's Force reindex."""
    if not paid_cache_run.refresh_requested(payload):
        return reason
    return f"{reason} {FORCE_REINDEX_FAILED_NOTE}" if reason else FORCE_REINDEX_FAILED_NOTE


def logged_file_type(extension: object, mime_type: object) -> dict[str, str]:
    """``extension`` and ``mime_type`` for index.end as the file-type registry knows them, else ``unknown``: the extension
    judged from a name with no real one is the text after its last dot, and a MIME type can carry ``name=`` parameters.
    Any payload value is accepted (a list, None): this only describes the record, so it never raises."""
    ext = file_types.normalize_extension(extension) if isinstance(extension, str) else ""
    mime = file_types.normalize_mime(mime_type) if isinstance(mime_type, str) else ""
    return {
        "extension": ext if file_types.by_extension(ext) is not None else "unknown",
        "mime_type": mime if file_types.by_mime(mime) is not None or file_types.mime_roles(mime) else "unknown",
    }


def requeue_updates(current: dict | None, *, store_only: bool) -> dict:
    """The fields that put a record back in line after a transient failure, from the record as it is stored: nothing for a
    record that already advanced past IN_PROGRESS. A retry stays in the run it is in; only a record from before the run fields
    existed gains its start."""
    updates: dict = {}
    if not current:
        return updates
    if store_only:
        # Its own statuses were never touched; only the marker goes back in line.
        updates["indexingStatus"] = ProgressStatus.QUEUED.value
    if current.get("parsingStatus") == ProgressStatus.IN_PROGRESS.value:
        updates["parsingStatus"] = ProgressStatus.NOT_STARTED.value
    if current.get("indexingStatus") == ProgressStatus.IN_PROGRESS.value:
        updates["indexingStatus"] = ProgressStatus.QUEUED.value
        updates["queuedAtTimestamp"] = get_epoch_timestamp_in_ms()
        updates.update(run_reference(current, WriteKind.QUEUE, updates["queuedAtTimestamp"]))
        if current.get("extractionStatus") != ProgressStatus.COMPLETED.value:
            updates["extractionStatus"] = ProgressStatus.NOT_STARTED.value
    return updates

_T = TypeVar("_T")

class RecordEventHandler(BaseEventService):
    def __init__(self, logger: Logger,
                config_service: ConfigurationService,
                event_processor: EventProcessor,
                producer: IMessagingProducer | None = None,
                ) -> None:

        self.logger = logger
        self.config_service = config_service

        self.event_processor : EventProcessor = event_processor
        self.producer = producer
        # One client per event loop: process_event runs on the consumer's
        # worker loop, and a consumer restart brings a new one. A client used
        # from a loop other than the one that opened its connections fails with
        # "attached to a different loop".
        self._redis_by_loop: dict[asyncio.AbstractEventLoop, Redis] = {}
        # The replay set only helps (see services/redis/advisory.py): its own clients, without retries and with short limits,
        # and one memory of a failure, so a Redis outage costs an event nothing instead of about 7 s per call.
        self._advisory_by_loop: dict[asyncio.AbstractEventLoop, Redis] = {}
        self._replay_outage = Outage(logger, "Replay set")
        # Edge-build requests failed since the last one that went through. An
        # outage fails one per code file; one traceback says it (O-12).
        self._edge_request_failures = 0
        # Connectors whose source paused all their records (see rate_limit_deferral).
        self._connector_pauses = ConnectorPauseGate(logger)
        # The file types an admin turned off, and when they were read.
        self._disabled_types: tuple[frozenset[str], float] | None = None
        # The producer's client is bound to the loop that created it — the main
        # loop this handler is constructed on (indexing_main.start_kafka_consumers).
        # process_event runs on the indexing consumer's worker-thread loop, so
        # every publish below is bridged back, the same way the consumer bridges
        # its own xack/re-queue (see indexing_consumer._run_on_main_loop).
        try:
            self._producer_loop: asyncio.AbstractEventLoop | None = (
                asyncio.get_running_loop()
            )
        except RuntimeError:
            self._producer_loop = None

    async def keep_refused_delete(self, message: StreamMessage) -> None:
        """Implements ``AbandonedMessageSink``. Raises when the entry cannot be saved."""
        if record_id := message.payload.get("recordId"):
            await self._save_redaction_intent(message.payload, str(record_id))

    async def _leave_redaction_intent(self, payload: dict, record_id: str) -> None:
        """``_save_redaction_intent`` that never raises (the caller acknowledges either way)."""
        try:
            await self._save_redaction_intent(payload, record_id)
        except Exception as exc:
            log_failure(self.logger, "conversation_redaction.intent_not_recorded", exc, include_error_text=False)

    async def _save_redaction_intent(self, payload: dict, record_id: str) -> None:
        """A delete given up on (refused for its age, or out of attempts) leaves the record's conversation redaction and
        its stored model outputs to the janitor: nothing else names them once the record is gone. The delete is
        confirmed, so settling redacts the record whatever the graph holds then, as the inline step does (an id pushed
        again is a new life; this text is the earlier one's), and purges the outputs only of an id the graph lacks."""
        bound = peek_org_context()
        org_id = payload.get("orgId") or (bound.org_id if bound is not None else None)
        if not isinstance(org_id, str) or not org_id:
            return
        await record_redaction_intent(
            self.config_service, org_id=org_id, connector_id=str(payload.get("connectorId") or "record"),
            record_ids=[record_id], armed=True, confirmed=True, event_id=bound.event_id if bound is not None else None,
        )

    async def _redact_conversations(self, org_id: str, record_ids: list[str]) -> None:
        """Deleted records' text leaves the org's stored conversations (through Node). Raises, so the broker
        redelivers; Node's redaction is idempotent."""
        await redact_record_text(self.config_service, org_id, record_ids)

    def _start_event(
        self, event_data: dict, spool_handle: SpoolHandle | None
    ) -> AsyncGenerator[PipelineEvent, None]:
        """``EventProcessor.on_event`` for one record. The spool file, when the download was large, is an argument of its
        own and never part of ``event_data`` (whose payload is serialised and republished); a record with no file
        calls it exactly as before."""
        if spool_handle is None:
            return self.event_processor.on_event(event_data)
        return self.event_processor.on_event(event_data, spool_handle=spool_handle)

    async def _refuse_too_large(self, record_id: str, extension: object) -> None:
        await self.__update_document_status(
            record_id=record_id,
            indexing_status=ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
            extraction_status=ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
            reason=file_too_large_to_read(extension),  # type: ignore[arg-type]
        )
        note(outcome="skipped", reason="too_large")

    async def _disabled_file_types(self) -> frozenset[str]:
        """The file types turned off in the KV store (or by FILE_TYPES_DISABLED when it has none)."""
        now = time.monotonic()
        if self._disabled_types is not None and now - self._disabled_types[1] < _DISABLED_TYPES_TTL_SECONDS:
            return self._disabled_types[0]
        try:
            config = await self.config_service.get_config(file_types.FILE_TYPES_CONFIG_KEY)
        except Exception:
            # Unreadable, the setting turns nothing off: every type indexes as it did before it existed.
            self.logger.warning("Could not read the disabled file types; none are disabled", exc_info=True)
            config = None
        if config is None:
            config = file_types.disabled_from_env(os.environ.get("FILE_TYPES_DISABLED"))
        keys = file_types.disabled_keys(config)
        self._disabled_types = (keys, now)
        return keys

    async def _redis_client(self) -> "Redis":
        loop = asyncio.get_running_loop()
        # A closed loop's client cannot be closed any more; dropping it is all
        # that is left to do.
        for stale in [lp for lp in self._redis_by_loop if lp.is_closed()]:
            del self._redis_by_loop[stale]
        redis = self._redis_by_loop.get(loop)
        if redis is None:
            redis = await redis_from_config_service(self.config_service)
            self._redis_by_loop[loop] = redis
        return redis

    async def _advisory_redis(self) -> "Redis":
        """The client of the replay set's reads and writes; raises at once inside the window after a failure."""
        self._replay_outage.check()
        loop = asyncio.get_running_loop()
        for stale in [lp for lp in self._advisory_by_loop if lp.is_closed()]:
            del self._advisory_by_loop[stale]
        redis = self._advisory_by_loop.get(loop)
        if redis is None:
            try:
                # The client's address is read from the configuration store first, which may itself be on this Redis and on the standard
                # client: bound that read too, and remember its failure like a command's.
                redis = await asyncio.wait_for(
                    redis_from_config_service(self.config_service, ADVISORY_OPTIONS), ADVISORY_SETUP_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                self._replay_outage.failed(exc)
                raise
            self._advisory_by_loop[loop] = redis
        return redis

    async def _advisory_call(self, call: Callable[["Redis"], Awaitable[_T]]) -> _T:
        redis = await self._advisory_redis()
        try:
            result = await call(redis)
        except Exception as exc:
            self._replay_outage.failed(exc)
            raise
        self._replay_outage.ok()
        return result

    async def _replay_entries(self, record_id: str, payload: dict) -> dict[str, replay_set.StoredDelivery] | None:
        """What the replay set holds for the record; None when it cannot be read."""
        try:
            return await self._advisory_call(lambda redis: replay_set.read_entries(redis, record_id, payload))
        except RedisAdvisoryDown:
            return None      # skipped inside the window of a failure that was already warned about
        except Exception as exc:
            platform_events.emit("indexing.replay_set.failed", operation="read")
            self.logger.warning("Replay set not read for record %s: %s", record_id, type(exc).__name__)
            return None

    async def _forget_replay_set(self, record_id: str) -> None:
        """A deleted record's replay set goes with it; a failure leaves it to its TTL."""
        try:
            await self._advisory_call(lambda redis: replay_set.forget_records(redis, [record_id]))
        except RedisAdvisoryDown:
            return      # skipped inside the window of a failure that was already warned about
        except Exception as exc:
            platform_events.emit("indexing.replay_set.failed", operation="forget")
            self.logger.warning("Replay set not removed for record %s: %s", record_id, type(exc).__name__)

    def _replay_ref(self, payload: dict) -> replay_set.DeliveryRef:
        event_id, delivery_id = payload.get(replay_set.EVENT_ID_KEY), payload.get(replay_set.DELIVERY_ID_KEY)
        flags = replay_set.flags_of(payload)

        async def remember(record_id: str, completed_at_ms: int) -> None:
            await self._advisory_call(lambda redis: replay_set.record_delivery(
                redis, record_id,
                event_id=str(event_id) if event_id else None,
                delivery_id=str(delivery_id) if delivery_id else None,
                flags=flags, completed_at_ms=completed_at_ms,
            ))

        return replay_set.DeliveryRef(
            event_id=str(event_id) if event_id else None,
            delivery_id=str(delivery_id) if delivery_id else None,
            flags=flags, remember=remember,
        )

    async def _discard_redis(self) -> None:
        redis = self._redis_by_loop.pop(asyncio.get_running_loop(), None)
        if redis is not None:
            await self._close_redis(redis)

    async def _close_redis(self, redis: "Redis") -> None:
        try:
            await redis.aclose()
        except Exception:
            self.logger.exception("Failed to close the record handler's Redis client")

    async def aclose(self) -> None:
        """Close every client on the loop that owns it."""
        clients, self._redis_by_loop = self._redis_by_loop, {}
        advisory, self._advisory_by_loop = self._advisory_by_loop, {}
        for loop, redis in [*clients.items(), *advisory.items()]:
            if loop.is_closed():
                continue
            try:
                await run_on_loop(loop, self._close_redis(redis), timeout=5.0)
            except Exception:
                self.logger.warning("Could not close a record handler Redis client", exc_info=True)

    @staticmethod
    def _is_redis_connection_error(exc: BaseException) -> bool:
        return isinstance(exc, (RedisConnectionError, RedisTimeoutError))

    def _entity_vector_store(self) -> Any | None:
        """Best-effort accessor for the entities-collection store.

        ``EventProcessor.sink_orchestrator`` defaults to ``None`` (only set
        when the HTTP-service pipeline is enabled), so a direct attribute
        chain can raise ``AttributeError`` and turn an otherwise-successful
        delete into a retried failure. Returns ``None`` when unavailable so
        callers can skip entity cleanup without failing the whole event.
        """
        return getattr(
            getattr(self.event_processor, "sink_orchestrator", None),
            "entity_vector_store",
            None,
        )

    # Statuses that already describe a finished record. Abandoning a duplicate
    # delivery of one of these must not rewrite it as a failure. FAILED is
    # included so that when the handler ran and recorded its own specific
    # reason, this does not overwrite it with the generic one — while a record
    # whose handler never ran still gets marked here.
    _SETTLED_STATUSES = frozenset({
        ProgressStatus.COMPLETED.value,
        ProgressStatus.EMPTY.value,
        ProgressStatus.AUTO_INDEX_OFF.value,
        ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
        ProgressStatus.FAILED.value,
        ProgressStatus.PASSWORD_PROTECTED.value,
    })
    # A live handler owns this record. The stale-IN_PROGRESS scan republishes
    # if that handler actually died; rewriting FAILED here races the worker
    # and is what the idle-drain backstop was doing to healthy PDFs.
    _IN_FLIGHT_STATUSES = frozenset({
        ProgressStatus.IN_PROGRESS.value,
    })

    record_leases: "RecordLeases | None" = None  # bound by the indexing service, next to the lease manager

    async def _claim_if_orphaned(self, record_id: str) -> str | None:
        """The record's lease, taken when no live holder (a duplicate delivery, a stage) has it, else ``None``.

        An IN_PROGRESS record nobody holds is orphaned. Holding the lease until the status write keeps a new delivery from
        starting on it in between.
        """
        leases = self.record_leases
        if leases is None or not leases.bound:
            return None  # cannot tell: leave it to the stale scan
        try:
            return await leases.claim(record_id)
        except Exception:
            return None

    async def on_message_abandoned(
        self,
        message: StreamMessage | None,
        *,
        reason: str,
        attempts: int,
        user_reason: str | None = None,
    ) -> None:
        """Put a record into a terminal state when its message is discarded.

        Implements ``AbandonedMessageSink``. Without this a discarded message
        leaves its record on whatever status it was created with — QUEUED —
        which no recovery path revisits, so the record is stranded silently and
        for ever.

        Never raises: the caller is on its way to an acknowledgement that has to
        happen either way. The record keeps ``user_reason`` when the consumer
        gave one (a refusal that names the file's size and the memory limit),
        else the generic retries-exhausted text: ``reason`` is only logged.
        """
        run_copy.end()  # the delivery's run is over; what is written here is not its
        # Given up after waiting for a parse slot every time: the server was busy, the file is not at fault.
        stored_reason = user_reason or (SERVER_TOO_BUSY if NOT_ADMITTED in reason else RETRIES_EXHAUSTED)
        if message is None:
            self.logger.log(
                # In a delivery's run (PostgreSQL decodes inside it) its index.end already says unparseable.
                logging.DEBUG if current_timeline() is not None else logging.ERROR,
                "Discarded an unparseable message (%s); no record could be identified",
                reason,
            )
            return

        payload = message.payload or {}
        record_id = payload.get("recordId")
        # In a record's run its index.end says it was given up on; these lines then only add detail.
        quiet = current_timeline() is not None
        if not record_id:
            # Bulk-delete, membership-sync and collection-delete events carry no
            # record; there is nothing to mark.
            self.logger.log(
                logging.DEBUG if quiet else logging.WARNING,
                "Discarded %s message with no recordId after %d attempt(s): %s",
                message.eventType,
                attempts,
                reason,
            )
            return

        record_id = str(record_id)
        if message.eventType == EventTypes.DELETE_RECORD.value:
            # A delete indexes nothing, so it has no indexing status to settle. Its record id may by now name a
            # live record (purged, then pushed again) that is waiting for its own index event.
            await self._leave_redaction_intent(payload, record_id)
            self.logger.log(
                logging.DEBUG if quiet else logging.WARNING,
                "Discarded deleteRecord for record %s after %d attempt(s); record status untouched: %s",
                record_id,
                attempts,
                reason,
            )
            return

        claim: str | None = None
        failed_set = False  # the swap to FAILED was made: the record's queued copies are due their turn
        try:
            record = await self.event_processor.graph_provider.get_document(
                record_id,
                CollectionNames.RECORDS.value,
                # Not for retry -- the consumer has already given up by the
                # time this runs, and the `except` below keeps this method to
                # its contract of never raising. It is so the log is true: an
                # unreadable graph answers None, and the line below would call
                # that "record no longer exists". Chasing a log line saying
                # exactly that, in a service whose graph was restarting, is
                # what this whole change came out of.
                raise_on_error=True,
            )
            if record is None:
                self.logger.log(
                    logging.DEBUG if quiet else logging.WARNING,
                    "Discarded message for record %s after %d attempt(s); "
                    "record no longer exists: %s",
                    record_id,
                    attempts,
                    reason,
                )
                return

            if is_parse_now(message.eventType, payload):
                # The reader waits on the marker; the record's own status is not touched.
                if _event_org(record, payload):
                    await self._mark_parse_now(record_id, record, ParseNowStatus.FAILED, reason=stored_reason)
                return

            if message.superseded:
                # The change that took the record over published its own event, or another run holds the record: that run
                # ends it and keeps or clears the refresh request. Copies of the replaced text are left to the stranded sweep.
                self.logger.log(
                    logging.DEBUG if quiet else logging.INFO,
                    "The run of record %s was superseded; status %s left to the run that follows",
                    record_id,
                    record.get("indexingStatus"),
                )
                return

            current_status = record.get("indexingStatus")
            # An in-flight record nobody holds: the delivery that was processing it ran out of attempts, nothing will
            # finish it, and the stale scan would hand it back with a fresh retry budget, for ever.
            if current_status in self._IN_FLIGHT_STATUSES:
                claim = await self._claim_if_orphaned(record_id)
            elif current_status == ProgressStatus.QUEUED.value and self.record_leases is not None and self.record_leases.bound:
                # A QUEUED record can already be another delivery's (a PostgreSQL row dead-lettered on its claim lets the
                # record's next message run, and it writes IN_PROGRESS only after its download): held, it is not ours to fail.
                claim = await self._claim_if_orphaned(record_id)
                if claim is None:
                    self.logger.log(
                        logging.DEBUG if quiet else logging.INFO,
                        "Discarded message for record %s after %d attempt(s); another delivery holds it, leaving it "
                        "QUEUED: %s",
                        record_id,
                        attempts,
                        reason,
                    )
                    return
            orphaned = claim is not None and current_status in self._IN_FLIGHT_STATUSES
            if SAVED_MEANWHILE_LABEL in reason or (
                NOT_RECORDED_LABEL in reason and (current_status not in SENT_BY_A_REBUILD or not is_live_record(record))
            ):
                # A rebuild that was handed back until the backstop. The record no longer waits as the rebuild left it: what it became stays.
                return
            if (
                message.eventType == EventTypes.UPDATE_RECORD.value
                and current_status == ProgressStatus.COMPLETED.value
                and SAME_BYTES_GIVE_UP_LABEL in reason
            ):
                # An update of an indexed record that was handed back until the backstop (its same-bytes skip could not
                # finish) never reached the membership sync, and nothing else will: the points keep the old container
                # arrays, so a grant through a group or app change stays invisible to a search that selects by them.
                await self._repair_membership_after_give_up(record_id, record, reason)
            if not orphaned and (current_status in self._SETTLED_STATUSES or current_status in self._IN_FLIGHT_STATUSES):
                self.logger.log(
                    logging.DEBUG if quiet else logging.INFO,
                    "Discarded message for record %s after %d attempt(s); "
                    "leaving status %s untouched: %s",
                    record_id,
                    attempts,
                    current_status,
                    reason,
                )
                if current_status == ProgressStatus.COMPLETED.value and messaging_env.stranded_record_republish_after_seconds <= 0:
                    # Copies that still wait for its result get none, and with the sweep off nothing sends them: FAILED, where a reindex can see them.
                    # This holds for every message given up on a finished record. It can also end a file with the same content that waits for
                    # another record: that file keeps its own index, and its own message or a reindex indexes it.
                    await self.event_processor.graph_provider.update_queued_duplicates_status(
                        record_id, ProgressStatus.FAILED.value, record.get("virtualRecordId"), reason=stored_reason,
                        run_md5=record.get("md5Checksum"))
                return

            # The check above is a read, so it cannot stand on its own: a
            # concurrent delivery can finish the record between that read and
            # this write, and an unconditional write would bury a COMPLETED
            # record as FAILED. Claim the transition from the exact status we
            # saw instead -- if anything moved it in the meantime the swap
            # misses, and whatever it became is not ours to overwrite.
            graph = self.event_processor.graph_provider
            if follows_its_content(record.get("connectorName")):
                # Both writes below fail the text read above, not one pushed since.
                begin_run_revision({**record, "_key": record_id})
                failed = {
                    "indexingStatus": ProgressStatus.FAILED.value,
                    **run_reference(record, WriteKind.FAILED, get_epoch_timestamp_in_ms()),  # the swap below stamps it itself
                }
                claimed = await write_end(graph, record_id, failed, [Cond("indexingStatus", EQ, current_status)])
            else:
                claimed = await graph.compare_and_set_indexing_status([record_id], current_status, ProgressStatus.FAILED.value)
            if not claimed:
                self.logger.info(
                    "Discarded message for record %s after %d attempt(s); it "
                    "moved on from %s before it could be marked, leaving it "
                    "alone: %s",
                    record_id,
                    attempts,
                    current_status,
                    reason,
                )
                return

            failed_set = True
            # The record is ours now (nothing else can swap out of FAILED), so
            # fill in the remaining fields through the usual writer, which also
            # preserves a completed extraction and mirrors parsingStatus.
            updated = await self.__update_document_status(
                record_id=record_id,
                indexing_status=ProgressStatus.FAILED.value,
                extraction_status=ProgressStatus.FAILED.value,
                reason=stored_reason,
            )
            if updated is None:
                # The status write is the only trace this record will ever get,
                # so a silent failure here recreates the bug this method exists
                # to fix.
                self.logger.error(
                    "Failed to mark record %s FAILED after its message was "
                    "discarded (%s); it may remain in %s",
                    record_id,
                    reason,
                    current_status,
                )
                return

            self.logger.log(
                logging.DEBUG if quiet else logging.ERROR,
                "Record %s marked FAILED: message discarded after %d attempt(s): %s",
                record_id,
                attempts,
                reason,
            )
            # The request this message carried ends with it (only that one: a newer request stays).
            await self._clear_intent(record_id, payload.get(refresh_intent.PAYLOAD_ID_KEY))
            # FAILED is terminal, so this may have been the repo's last file:
            # without asking here, the repo waits for an unrelated change.
            await self._request_code_edge_build_if_repo_drained(record_id, record)
        except Exception as e:
            self.logger.error(
                "Error while marking record %s FAILED after its message was "
                "discarded (%s): %s",
                record_id,
                reason,
                error_text(e),
                exc_info=True,
            )
        finally:
            if failed_set:
                # Its queued copies were parked behind it, whether it was in flight or handed back QUEUED (a hand-back
                # that reached the backstop): FAILED is terminal, so the next one gets its turn, even when a step after
                # the swap failed. It handles its own failures.
                await self._trigger_next_queued_duplicate(record_id, record.get("virtualRecordId"), run_md5=record.get("md5Checksum"))
            if claim is not None and self.record_leases is not None:
                await self.record_leases.release(record_id, claim)

    async def _clear_membership_pending(self, record_id: object, prior_reason: object = None) -> None:
        """The repair ran: put back the reason the record had before the pending one. Best effort; it only replaces
        the pending reason itself, and only while the record is at the revision it was read at."""
        if not isinstance(record_id, str) or not record_id:
            return
        try:
            graph = self.event_processor.graph_provider
            record = await graph.get_document(record_id, CollectionNames.RECORDS.value)
            if record and record.get("reason") == MEMBERSHIP_SYNC_PENDING and record.get("contentRev"):
                await graph.update_node_fields_if_match(
                    record_id, CollectionNames.RECORDS.value,
                    {"reason": prior_reason if isinstance(prior_reason, str) and prior_reason else None},
                    {"contentRev": str(record["contentRev"]), "reason": MEMBERSHIP_SYNC_PENDING},
                )
        except Exception as exc:
            self.logger.warning("Could not clear the pending membership reason of %s: %s", record_id, type(exc).__name__)

    async def _repair_membership_after_give_up(self, record_id: str, record: dict, reason: str) -> None:
        """Make a membership sync that was given up on visible and queue its repair. Never raises.

        The record stays COMPLETED. It gets a reason naming what is pending, its points' scope stamps are marked
        stale (a stale stamp is never trusted over the graph), and one ``syncVectorMembership`` event is published
        for its vrid: the same repair the connector path uses, idempotent, and given up on by the consumer like any
        event if it fails again (this runs once per abandoned message, so it cannot loop)."""
        vrid = record.get("virtualRecordId")
        org_id = record.get("orgId")
        if not vrid or not org_id:
            return
        self.logger.error(
            "Record %s: the vector membership of its update was not applied (%s); marking it stale and queueing a sync",
            record_id, reason,
        )
        graph = self.event_processor.graph_provider
        prior_reason = record.get("reason")
        content_rev = record.get("contentRev")
        # Whether this request owns the pending reason, and so the reason to put back. When an earlier request already
        # did (the record shows the pending reason), this one only queues a sync: the earlier one carries the original.
        marked = False
        try:
            # Only while the record still has the revision and the reason this give-up read: a real update, or a
            # reason written since, owns the record. The reason it had is carried on the queued sync, to be put back.
            if content_rev and prior_reason != MEMBERSHIP_SYNC_PENDING:
                marked = bool(
                    await graph.update_node_fields_if_match(
                        record_id, CollectionNames.RECORDS.value, {"reason": MEMBERSHIP_SYNC_PENDING},
                        {"contentRev": str(content_rev), "reason": prior_reason},
                    )
                )
        except Exception as exc:
            self.logger.error("Could not record the pending membership sync of %s: %s", record_id, type(exc).__name__)
        try:
            pipeline = self.event_processor.processor.indexing_pipeline
            with for_org(str(org_id), job="same-bytes-give-up"):
                await mark_scope_stale(
                    pipeline.vector_db_service, pipeline.collection_locator, str(vrid), self.logger
                )
        except Exception as exc:
            self.logger.error("Could not mark the scope of %s stale: %s", vrid, type(exc).__name__)
        if self.producer is None:
            await self._undo_pending_reason(record_id, content_rev, prior_reason, marked=marked)
            return
        try:
            await run_on_loop(
                self._producer_loop,
                self.producer.send_event(
                    topic=Topic.RECORD_EVENTS.value,
                    event_type=EventTypes.SYNC_VECTOR_MEMBERSHIP.value,
                    payload={
                        "virtualRecordId": str(vrid),
                        "orgId": str(org_id),
                        "connectorId": record.get("connectorId"),
                        # Which record shows the pending reason this request set, for the sync to put right once it has
                        # run; absent when this request set nothing, so it cannot clear what another one will restore.
                        **({"pendingReasonRecordId": record_id, "priorReason": prior_reason} if marked else {}),
                    },
                    key=str(vrid),
                ),
            )
        except Exception as exc:
            self.logger.error("Could not queue the membership sync of %s: %s", vrid, type(exc).__name__)
            await self._undo_pending_reason(record_id, content_rev, prior_reason, marked=marked)

    async def _undo_pending_reason(self, record_id: str, content_rev: object, prior_reason: object, *, marked: bool) -> None:
        """The sync that was to put the reason back was not queued: put it back now, while it is still the pending one,
        so the reason the record had is not lost with the event. A later give-up can mark it again."""
        if not marked or not content_rev:
            return
        try:
            await self.event_processor.graph_provider.update_node_fields_if_match(
                record_id, CollectionNames.RECORDS.value,
                {"reason": prior_reason if isinstance(prior_reason, str) and prior_reason else None},
                {"contentRev": str(content_rev), "reason": MEMBERSHIP_SYNC_PENDING},
            )
        except Exception as exc:
            self.logger.error("Could not put back the reason of %s: %s", record_id, type(exc).__name__)

    async def on_recovery_exhausted(
        self, record_id: str, *, resume_enrichment: bool, intent_id: str | None = None
    ) -> None:
        """End a record stale recovery has given up on, and move its queued copies on.

        Implements ``ExhaustedRecordSink``. The copies are parked behind this
        record with their messages acknowledged, and the stranded sweep skips
        them, so this is what releases them. Raises when the record could not
        be marked, so the next recovery pass tries again.
        """
        if resume_enrichment:
            # Searchable already: only the enrichment fails, and the copies
            # take the record's indexing with it. The request this recovery served ends with it, unless the helper left
            # more work to stale recovery (then the request is still needed).
            if await self._fail_resumed_enrichment(record_id):
                await self._clear_intent(record_id, intent_id)
            return
        record = await self.event_processor.graph_provider.get_document(
            record_id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        if record is None:
            return
        if follows_its_content(record.get("connectorName")):
            # Fails the text read above, not one pushed since.
            begin_run_revision({**record, "_key": record_id})
        updated = await self.__update_document_status(
            record_id=record_id,
            indexing_status=ProgressStatus.FAILED.value,
            extraction_status=ProgressStatus.FAILED.value,
            reason=RETRIES_EXHAUSTED,
        )
        if updated is None:
            raise IndexingError(
                f"Could not mark record {record_id} failed after recovery gave up",
                details={"record_id": record_id},
            )
        self.logger.error("Record %s marked FAILED: stale recovery gave up on it", record_id)
        # Only the request this recovery served (it had a budget of its own): one made since stays.
        await self._clear_intent(record_id, intent_id)
        # Retried transient failures, not the file: the next copy gets its turn.
        await self._trigger_next_queued_duplicate(record_id, record.get("virtualRecordId"), run_md5=record.get("md5Checksum"))

    async def _mark_parse_now(
        self, record_id: str, record: dict, status: ParseNowStatus, *, reason: str | None = None
    ) -> None:
        """Write the parse-now marker for a status that is not STORED. Never raises, and never
        replaces a STORED marker of the revision the record is on, nor a permanent outcome
        (password, file type, empty, needs a model) with FAILED."""
        rev = record.get("contentRev")
        if record.get(PARSE_NOW_STATUS) == ParseNowStatus.STORED.value and record.get(PARSE_NOW_REV) == rev:
            return
        # The abandon hook runs after a terminal error already wrote its own marker.
        if status is ParseNowStatus.FAILED and terminal_marker_status(record) is not None:
            return
        try:
            await self.event_processor.graph_provider.update_node(
                record_id, CollectionNames.RECORDS.value, marker_fields(status, rev, reason),
            )
        except Exception as exc:
            self.logger.warning("Could not write parse-now status %s of record %s: %s", status.value, record_id, error_text(exc))

    async def _mark_parse_now_empty(self, record_id: str) -> None:
        """Tell the waiting reader there is nothing to read, only while that is still so: a marker written over content
        that arrived meanwhile would answer "empty" for it from then on."""
        await self.event_processor.graph_provider.update_node_fields_if(
            record_id, CollectionNames.RECORDS.value, marker_fields(ParseNowStatus.EMPTY, None),
            [Cond("storageDocumentId", IS_NULL)],
        )

    async def _parse_now_refusal(self, record: dict, payload: dict) -> tuple[str, bool] | None:
        """Why a parse-now event is not run, as (reason, whether it is just redundant); None to run it.

        Everything the producer checked is checked again here: the event travels through a broker, and
        a record can be moved, trashed or have its access revoked before it is read.
        """
        record_id = str(payload.get("recordId"))
        org_id = _event_org(record, payload)
        if not org_id:
            return "the record is not in the organisation named by the event", False
        if is_searchable_record(record):
            return "the record is already readable", True
        if record.get("indexingStatus") not in PARSE_NOW_ELIGIBLE_STATUSES:
            return f"the record's status {record.get('indexingStatus')} is not one to parse on demand", False
        rev = record.get("contentRev")
        if rev and record.get(PARSE_NOW_STATUS) == ParseNowStatus.STORED.value and record.get(PARSE_NOW_REV) == rev:
            return "the record's content is already stored at its current revision", True
        if is_folder_record(record, payload.get("mimeType")):
            return "a folder has no content to parse", False
        if is_fields_only(record):
            return "a release or iteration has no content to parse", False
        user_id = payload.get("requestedByUserId")
        if not user_id:
            return "the event names no requesting user", False
        access = await self.event_processor.graph_provider.check_record_access_with_details(
            str(user_id), str(org_id), record_id
        )
        if not access:
            return _PARSE_NOW_NO_ACCESS, False
        return None

    async def _release_pending_copy(self, record_id: str, org_id: str | None) -> None:
        """A record failed for good: the replacement copy it was writing is released (it kept serving its old one).

        The FAILED write already made that copy unheld for every sweep; this removes the field and deletes the copy through the
        holder-checked paths. A failure is logged: the orphan sweep reclaims the copy."""
        orchestrator = getattr(getattr(self.event_processor, "processor", None), "sink_orchestrator", None)
        swap = getattr(orchestrator, "swap", None)
        if swap is None or not org_id:
            return
        attempt = keep_old_copy.current_swap(record_id)
        try:
            await swap.release_failed(record_id, org_id, attempt.new_vrid if attempt is not None else None)
        except Exception as exc:
            self.logger.warning("Replacement copy of record %s not released: %s", record_id, type(exc).__name__)

    async def _propagate_primary_failure_to_queued_duplicates(
        self,
        record_id: str,
        virtual_record_id: str | None,
        reason: str | None,
        *,
        run_md5: str | None,
        status: ProgressStatus = ProgressStatus.FAILED,
    ) -> None:
        """Mark same-MD5 QUEUED copies with the primary's terminal *status* (FAILED or PASSWORD_PROTECTED).

        Does not re-run indexing for queued copies. Re-OCR on identical content
        would usually repeat the same failure (e.g. rate limits) and waste resources.
        ``run_md5`` is of the content that failed: a record replaced while the run worked holds other content, so its copies keep waiting.
        """
        try:
            propagated_reason = (
                duplicate_password_protected(reason)
                if status is ProgressStatus.PASSWORD_PROTECTED
                else duplicate_failed(reason)
            )
            copies: list[str] = []
            updated = await self.event_processor.graph_provider.update_queued_duplicates_status(
                record_id,
                status.value,
                virtual_record_id,
                reason=propagated_reason,
                promoted_ids=copies,
                run_md5=run_md5,
            )
            if updated > 0:
                self.logger.info(
                    "Propagated primary failure to %d queued duplicate(s) for record %s",
                    updated,
                    record_id,
                )
                await self.request_code_edge_builds_for_copies(record_id, virtual_record_id, copies)
            else:
                self.logger.debug(
                    "No queued duplicates to update after primary failure for record %s",
                    record_id,
                )
        except Exception as e:
            self.logger.warning(
                "Failed to propagate primary failure to queued duplicates for %s: %s",
                record_id,
                error_text(e),
            )

    async def _delete_connector_entities(self, payload: dict) -> None:
        """Remove a deleted connector's footprint from the entities collection:
        shared taxonomy points lose it and its record groups, the rest go.
        Raises so the consumer retries, then dead-letters."""
        org_id, connector_id = payload.get("orgId"), payload.get("connectorId")
        if not org_id or not connector_id:
            # A producer bug no retry can fix: TERMINAL.
            raise ProcessingError(
                "deleteConnectorEntities needs orgId and connectorId",
                details={"payload_keys": sorted(payload.keys())},
            )
        store = self._entity_vector_store()
        if store is None:
            # Retried, not acked: an ack would leave the points for good. The
            # indexing service always wires a store, so this is a miswiring.
            raise IndexingError(
                f"No entity store to clean connector {connector_id}",
                details={"org_id": org_id, "connector_id": connector_id},
            )
        graph_provider = self.event_processor.graph_provider
        # Before the cleanup: a delete recorded while it runs is not settled by it.
        pending = unread = None
        try:
            pending = await read_pending_entity_cleanup(self.config_service, org_id=org_id, connector_id=connector_id)
        except Exception as exc:
            unread = exc
        try:
            await store.delete_entities_by_connector(
                org_id=org_id,
                connector_id=connector_id,
                # [] means the graph knew of none; only None makes the store
                # recover them from its own points.
                record_group_ids=payload.get("recordGroupIds"),
                membership_lookup=lambda refs: graph_provider.get_taxonomy_entity_membership(refs, org_id),
            )
        except Exception as exc:
            raise IndexingError(
                f"Entity cleanup for connector {connector_id} did not complete",
                details={"org_id": org_id, "connector_id": connector_id},
            ) from exc
        self.logger.info("Entity points removed for connector %s (org %s)", connector_id, org_id)
        if unread is not None or (
            pending is not None and not await clear_pending_entity_cleanup(self.config_service, pending)
        ):
            # The rebuild loop runs the intent again; cleanup is idempotent.
            self.logger.warning("Entity cleanup intent for connector %s not cleared", connector_id)

    async def _reconcile_pending_duplicates(
        self,
        record_id: str,
        virtual_record_id: str | None,
        own: OwnPromotion | None = None,
    ) -> None:
        """Reconcile the primary's promoted duplicates and clear its
        ``duplicateReconcilePending`` flag once every sibling has its taxonomy.

        The flag is set by the promotion write itself (both providers), so no
        crash between promotion and copy can lose it; an attempt that fails
        leaves it for ``retry_pending_duplicate_reconciles`` in stale-record
        recovery, and so does one that runs out of time. Neither fails the
        delivery: the record is indexed, and a redelivery would start over.
        """
        try:
            async with asyncio.timeout(RECONCILE_INLINE_LIMIT_S):
                # The arm token this reconcile starts from: a promotion made meanwhile keeps its flag.
                token = own.token if own else await read_reconcile_token(self.event_processor.graph_provider, record_id)
                for attempt in range(RECONCILE_ATTEMPTS):
                    if attempt:
                        await asyncio.sleep(RECONCILE_RETRY_DELAY_SECONDS)
                    done = await self._reconcile_promoted_duplicates(record_id, virtual_record_id, own.copy_ids if own else None)
                    if done is None:
                        break
                    if done:
                        try:
                            await clear_pending_reconcile(self.event_processor.graph_provider, record_id, token)
                        except Exception as e:
                            # Only costs one redundant reconcile on the next event.
                            self.logger.warning(
                                "Could not clear the reconcile flag on record %s: %s", record_id, error_text(e),
                            )
                        return
        except Exception as e:
            self.logger.warning("The duplicates of record %s were not all reconciled: %s", record_id, type(e).__name__)
        if await rearm_failed_reconcile(self.event_processor.graph_provider, self.logger, record_id):
            self.logger.warning(
                "Duplicates of record %s still need reconciling; left pending for the recovery retry",
                record_id,
            )

    async def _reconcile_promoted_duplicates(
        self,
        record_id: str,
        virtual_record_id: str | None,
        only: frozenset[str] | None = None,
    ) -> bool | None:
        """Copy taxonomy edges and entities-collection state to duplicates
        that were parked QUEUED while this record indexed, now that
        ``update_queued_duplicates_status`` has promoted them.

        A duplicate arriving *after* the primary already finished gets its
        taxonomy edges copied and entities synced inline, in
        ``EventProcessor._check_duplicate_by_md5``. A duplicate arriving
        *while* the primary was still in flight is parked QUEUED instead and,
        until now, only had its status fields copied here when the primary
        finished — this fills in the taxonomy-edge copy and entities-vector
        sync that path was missing.

        Idempotent; returns whether every sibling (``only``: every one of those) was reconciled, None when the time
        ran out first. See
        ``DuplicateReconciler``, which the stale-record recovery loop also
        uses to retry a reconcile left pending.
        """
        return await DuplicateReconciler(
            graph_provider=self.event_processor.graph_provider,
            sink=getattr(self.event_processor, "sink_orchestrator", None),
            sync_vector_membership=self.event_processor.sync_vector_membership,
            logger=self.logger,
        ).reconcile(record_id, virtual_record_id, only=only, budget_s=RECONCILE_SLICE_S)

    async def _switch_off_again(self, record_id: str, record: dict) -> None:
        """Automatic indexing is off for a record the rebuild claimed, and its own run must see that: a rebuild does not index newer content."""
        claim = record.get(REBUILD_CLAIM)
        if claim is None:
            return
        # The mark that a connector turn-off left is set only by a write that has the status and the reason.
        reason = {"reason": CONNECTOR_OFF} if record.get("reason") == CONNECTOR_OFF else {}
        await self.event_processor.graph_provider.update_nodes_fields_if_match(CollectionNames.RECORDS.value, [(
            record_id,
            {"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, REBUILD_CLAIM: None, **reason},
            {"indexingStatus": ProgressStatus.QUEUED.value, REBUILD_CLAIM: claim},
        )])

    async def _send_for_its_own_run(self, record_id: str, record: dict) -> None:
        graph, file_record = self.event_processor.graph_provider, None
        if record.get("recordType") == RecordTypes.FILE.value:
            file_record = await graph.get_document(record_id, CollectionNames.FILES.value, raise_on_error=True)
        payload = await graph._create_reindex_event_payload(record, file_record)
        if not await self._publish_reindex_event(record_id, payload):
            raise IndexingError("The message broker did not accept the record's own run", details={"record_id": record_id})
        self.logger.info("Record %s is sent to be indexed: it was given no stored copy of the content it has now", record_id)

    async def _publish_reindex_event(self, record_id: str, payload: dict) -> bool:
        if not self.producer:
            raise IndexingError("No messaging producer configured; cannot publish newRecord event")
        # No timeout: a slow broker send is not a failure, and the send is
        # shielded on the producer loop either way.
        return await run_on_loop(
            self._producer_loop,
            self.producer.send_event(
                topic=Topic.RECORD_EVENTS.value,
                event_type="newRecord",
                payload=payload,
                key=str(record_id),
            ),
        )

    async def _read_gating_app(self, connector_id: str) -> dict | None:
        # Raising, as the connector check does: an unreadable graph must not look like a deleted connector.
        return await self.event_processor.graph_provider.get_document(
            connector_id, CollectionNames.APPS.value, raise_on_error=True
        )

    async def _end_enrichment_without_running(
        self,
        record_id: str,
        reason: str,
        extraction_status: str = ProgressStatus.NOT_STARTED.value,
    ) -> None:
        """Give up a cut-short enrichment that will not be resumed, keeping the record indexed.

        NOT_STARTED is the status deferred enrichment ends in, which promotion
        treats as final, so the QUEUED copies are released with it and enrich
        on their own reindex. FAILED would report an error that never happened,
        and AUTO_INDEX_OFF would be copied onto copies whose connectors are on.
        FAILED is for a resumed enrichment whose attempts all failed.
        """
        self.logger.info("Ending the cut-short enrichment of record %s without running it: %s", record_id, reason)
        updated = await self.event_processor.graph_provider.update_node(
            record_id,
            CollectionNames.RECORDS.value,
            {
                "extractionStatus": extraction_status,
                "processingStartedAt": None,
                "reason": reason,
            },
        )
        if not updated:
            raise IndexingError(
                f"Could not end the enrichment of record {record_id}",
                details={"record_id": record_id},
            )

    @staticmethod
    def _rate_limited_since_ms(record: dict | None) -> int | None:
        """When this record was first handed back for a model provider's rate limit (ms), or None (a record from before the
        field, or never handed back: the field is read tolerating its absence)."""
        value = (record or {}).get(RATE_LIMITED_SINCE_MS_FIELD)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None

    def _rate_limited_too_long(
        self, record_id: str, record: dict | None, wait_s: float, *, budget: bool = False, refused: bool = False,
        waiting_for: str | None = None,
    ) -> ProviderRateLimitedTooLongError | None:
        """The error that ends the record when one more hand-back for ``wait_s`` would carry it past ``RATE_LIMIT_MAX_WAIT_S`` of
        wall time since its first hand-back; None while it is within the limit (or has never been handed back)."""
        since = self._rate_limited_since_ms(record)
        limit_s = messaging_env.rate_limit_max_wait_seconds
        # The first hand-back has no start time yet: its own wait is compared with the whole allowance.
        elapsed_s = ((self._handback_clock_ms(record) - since) / 1000.0 if since is not None else 0.0) + wait_s
        if elapsed_s <= limit_s:
            return None
        hours = limit_s / 3600.0
        if waiting_for is not None:
            self.logger.warning(
                f"Record {record_id} has waited {elapsed_s / 3600.0:.1f} h for a service it needs "
                f"(limit {hours:g} h): failing it"
            )
            label = {"docling": "The document reader"}.get(waiting_for, "The parsing service")
            return DependencyUnavailableTooLongError(
                f"{label} was not available for this file for over {hours:g} hours, so PipesHub stopped trying. "
                "Reindex it later.",
                doc_id=record_id,
            )
        self.logger.warning(
            f"Record {record_id} has been rate-limited by its model provider for {elapsed_s / 3600.0:.1f} h "
            f"(limit {hours:g} h): failing it"
        )
        if budget:
            return ProviderRateLimitedTooLongError(
                f"The model budget stayed spent for over {hours:g} hours, so PipesHub stopped trying. "
                f"Raise the limit or wait for it to reset, then reindex the file.",
                doc_id=record_id,
            )
        return ProviderRateLimitedTooLongError(
            (
                f"The model provider was not available for this file for over {hours:g} hours, so PipesHub stopped trying. "
                if refused
                else f"The model provider kept rate limiting this file for over {hours:g} hours, so PipesHub stopped trying. "
            )
            + "Reindex it later.",
            doc_id=record_id,
        )

    def _carried_outage_start(self, record_id: str, payload: dict, now_ms: int) -> int | None:
        """The start of the outage the message carries (ms), or None when it carries none or one that cannot be believed: not a finite
        number, in the future, or older than ``RATE_LIMIT_MAX_WAIT_S`` (a stale copy, e.g. one an older release re-published). Such a
        value is ignored and logged, and the outage's clock starts now."""
        carried = payload.get(OUTAGE_SINCE_FIELD)
        if carried is None:
            return None
        oldest = now_ms - messaging_env.rate_limit_max_wait_seconds * 1000.0
        if isinstance(carried, (int, float)) and not isinstance(carried, bool) and math.isfinite(carried) and oldest <= carried <= now_ms:
            return int(carried)
        log_event(self.logger, "index.dependency_outage_start_ignored", record_id=record_id, kind="not_a_recent_start")
        return None

    def _deferred_handback(self, record_id: str, payload: dict, remaining_s: float) -> RequeueWithoutAttempt:
        """The hand-back of a delivery that arrives inside a stored wait: for the dependency's outage when the message carries one
        (its own event, one per cause), else for a provider's rate limit."""
        now = get_epoch_timestamp_in_ms()
        carried = self._carried_outage_start(record_id, payload, now)
        if carried is not None:
            name = str(payload.get(OUTAGE_DEPENDENCY_FIELD) or "parsing_service")
            waited_s = max(0.0, (now - carried) / 1000.0)
            log_event(
                self.logger,
                "index.dependency_unavailable",
                level=logging.WARNING if waited_s >= LONG_WAIT_WARNING_S else logging.INFO,
                record_id=record_id,
                dependency=name,
                waited_s=round(waited_s),
                next_wait_s=round(remaining_s),
                cause_type="StoredWait",
            )
            return DependencyUnavailableRequeue(
                f"{record_id}: handed back for the wait of {name}", delay_s=remaining_s, since_ms=carried, dependency=name
            )
        return ProviderRateLimitRequeue(f"{record_id}: handed back for a provider's rate limit", delay_s=remaining_s)

    async def _wait_out_dependency(
        self, exc: BaseException, record_id: str, record: dict | None, payload: dict
    ) -> DependencyUnavailableRequeue | DependencyUnavailableTooLongError | None:
        """What to raise for a failure that says a service the record needs is unavailable (``dependency_outage``): the hand-back
        that waits for it without an attempt, or, once the outage has lasted ``RATE_LIMIT_MAX_WAIT_S``, the error that fails the
        record. The outage's start is carried in the message (``OUTAGE_SINCE_FIELD``), so the bound holds without the record's
        deferral fields; a consumer keeps it across the hand-backs made before a parse returned and drops it when a counted failure, or a hand-back after a parse returned, is re-published (the dependency answered).
        None when ``exc`` is not an outage: it is counted as it always was."""
        outage = dependency_outage(exc)
        if outage is None:
            return None
        now = get_epoch_timestamp_in_ms()
        since = self._carried_outage_start(record_id, payload, now) or now
        delay = handback_delay_s(outage.wait_s, since, now)
        too_long = self._rate_limited_too_long(
            record_id, {RATE_LIMITED_SINCE_MS_FIELD: since}, delay, waiting_for=outage.dependency
        )
        if too_long is not None:
            return too_long
        await self._note_outage_wait(record_id, record, delay, outage.reason)
        waited_s = (now - since) / 1000.0
        log_event(
            self.logger,
            "index.dependency_unavailable",
            level=logging.WARNING if waited_s >= LONG_WAIT_WARNING_S else logging.INFO,
            record_id=record_id,
            dependency=outage.dependency,
            waited_s=round(waited_s),
            next_wait_s=round(delay),
            cause_type=type(exc.__cause__ or exc).__name__,
        )
        return DependencyUnavailableRequeue(
            f"{record_id}: {exc}", delay_s=delay, since_ms=since, dependency=outage.dependency, reason=outage.reason
        )

    async def _note_outage_wait(self, record_id: str, record: dict | None, delay_s: float, reason: str) -> None:
        """Best effort, and only a cache of what the message carries: tell the recovery scans the record waits (``deferredUntilMs``)
        and, for a record still queued that never started (the attempt failed before the in-progress write), show what it waits
        for and when it was queued, only when that changes anything and only while the record is still QUEUED (a conditional
        write, so a delivery that has started it meanwhile is not overwritten). A record being processed is written by the
        handler's own hand-back write."""
        graph = self.event_processor.graph_provider
        try:
            # Read again: the handler let go of its copy while the file was downloaded.
            record = await graph.get_document(record_id, CollectionNames.RECORDS.value) or record
            if messaging_env.record_deferral_fields_write:
                await graph.update_node(
                    record_id, CollectionNames.RECORDS.value,
                    {DEFERRED_UNTIL_FIELD: self._handback_clock_ms(record) + handback_wait_ms(delay_s)},
                )
            if (record or {}).get("indexingStatus") == ProgressStatus.QUEUED.value and (record or {}).get("reason") != reason:
                await graph.update_node_fields_if_match(
                    record_id, CollectionNames.RECORDS.value,
                    {"queuedAtTimestamp": get_epoch_timestamp_in_ms(), "reason": reason},
                    {"indexingStatus": ProgressStatus.QUEUED.value},
                )
        except Exception as exc:
            self.logger.warning(f"Could not note the outage wait of record {record_id}: {type(exc).__name__}")

    async def _hand_back_for_provider_wait(self, record_id: str, record: dict | None, wait_s: float) -> bool:
        """Store the wait a record is handed back for (``deferredUntilMs``: the recovery scans leave it alone until then) and
        the time of its first hand-back (``rateLimitedSinceMs``, set once, never moved: what bounds the hand-backs). False,
        and nothing to hand back, when the fields are not written in this release (``RECORD_DEFERRAL_FIELDS_WRITE`` off) or
        the write fails: the failure stays an ordinary one, counted by its delivery attempts, because nothing would bound it."""
        if not messaging_env.record_deferral_fields_write:
            return False
        # The deadline is measured from the later of now and the previous deadline, so the chain of deadlines advances by at
        # least each wait whatever this consumer's clock says (the elapsed time read from it never shrinks).
        now = get_epoch_timestamp_in_ms()
        base = self._handback_clock_ms(record)
        try:
            stored = await self.event_processor.graph_provider.update_node(
                record_id,
                CollectionNames.RECORDS.value,
                {
                    DEFERRED_UNTIL_FIELD: base + handback_wait_ms(wait_s),
                    RATE_LIMITED_SINCE_MS_FIELD: self._rate_limited_since_ms(record) or now,
                },
            )
        except Exception as exc:
            self.logger.warning(f"Could not record the rate-limit wait of record {record_id}; not handing it back: {error_text(exc)}")
            return False
        if not stored:
            # A store answers False for an update it did not apply: the bound is not there, so nothing would bound the record.
            self.logger.warning(f"The rate-limit wait of record {record_id} was not stored; not handing it back")
            return False
        return True

    async def _end_provider_rate_limit_total(self, record_id: str, record: dict | None) -> None:
        """The record ended (indexed or failed): the time it spent rate-limited starts from zero next time (best effort). Not
        written at all while ``RECORD_DEFERRAL_FIELDS_WRITE`` is off: an older record schema refuses the field."""
        if not messaging_env.record_deferral_fields_write:
            return
        if not record or record.get(RATE_LIMITED_SINCE_MS_FIELD) is None:
            return
        try:
            await self.event_processor.graph_provider.update_node(
                record_id, CollectionNames.RECORDS.value, {RATE_LIMITED_SINCE_MS_FIELD: None}
            )
        except Exception as exc:
            self.logger.warning(f"Could not clear the rate-limit total of record {record_id}: {error_text(exc)}")

    @staticmethod
    def _handback_clock_ms(record: dict | None) -> int:
        """The time to measure a record's rate-limited time against: now, but never earlier than the end of its last
        hand-back's wait. Both stamps came from some consumer's clock; one running behind the writer's would otherwise make the
        elapsed time (and so the backoff) shrink. Derived only from what the record carries, so it never goes back."""
        now = get_epoch_timestamp_in_ms()
        until = (record or {}).get(DEFERRED_UNTIL_FIELD)
        return max(now, int(until)) if isinstance(until, (int, float)) and not isinstance(until, bool) else now

    @staticmethod
    def _handback_remaining_s(record: dict | None) -> float | None:
        """Seconds left of the wait a record was handed back for (``deferredUntilMs``), or None when there is none or it is
        over. Only read while ``RECORD_DEFERRAL_FIELDS_WRITE`` is on."""
        if not messaging_env.record_deferral_fields_write or not record:
            return None
        until = record.get(DEFERRED_UNTIL_FIELD)
        if not isinstance(until, (int, float)) or isinstance(until, bool):
            return None
        remaining_ms = until - get_epoch_timestamp_in_ms()
        return remaining_ms / 1000.0 if remaining_ms > 0 else None

    async def _clear_handed_back_wait(self, record_id: str, record: dict | None) -> None:
        """The record is being processed again: the wait it was handed back for is over (best effort). Not written while
        ``RECORD_DEFERRAL_FIELDS_WRITE`` is off."""
        if not messaging_env.record_deferral_fields_write or not record or record.get(DEFERRED_UNTIL_FIELD) is None:
            return
        try:
            await self.event_processor.graph_provider.update_node(
                record_id, CollectionNames.RECORDS.value, {DEFERRED_UNTIL_FIELD: None}
            )
        except Exception as exc:
            self.logger.warning(f"Could not clear the rate-limit wait of record {record_id}: {error_text(exc)}")

    async def _enrichment_still_cut_short(self, record_id: str, *, unreadable: bool = True) -> bool:
        """Whether the record is indexed with its enrichment still running.

        For a resumed enrichment, False only on proof that this attempt
        re-indexed the record: an unreadable record proves nothing, and the
        FAILED/FAILED write it would otherwise get makes a searchable record
        unsearchable; the resumed-enrichment exit writes only extraction, so it
        is the safe one. ``unreadable`` is the answer when the re-read fails.
        """
        try:
            current = await self.event_processor.graph_provider.get_document(
                record_id, CollectionNames.RECORDS.value, raise_on_error=True
            )
        except Exception as e:
            self.logger.warning(
                "Could not re-read record %s after its last attempt: %s", record_id, error_text(e),
            )
            return unreadable
        return bool(current) and (
            current.get("indexingStatus") == ProgressStatus.COMPLETED.value
            and current.get("extractionStatus") == ProgressStatus.IN_PROGRESS.value
        )

    async def _fail_resumed_enrichment(self, record_id: str) -> bool:
        """End a resumed enrichment whose attempts all failed as FAILED and release its copies.

        Never raises: the attempt's own exception is already on its way out.
        If the copies cannot be released, the enrichment is put back as
        running with a fresh start time, so stale recovery tries again later.
        Returns True when the run ended, False when more work was left to stale recovery.
        """
        try:
            await self._end_enrichment_without_running(
                record_id, ENRICHMENT_FAILED, extraction_status=ProgressStatus.FAILED.value
            )
            await self._release_queued_copies(record_id)
            # Best effort and nested: a failed write must not change the retry path below.
            await self._end_provider_rate_limit_total(record_id, {RATE_LIMITED_SINCE_MS_FIELD: 1})
            return True
        except Exception as e:
            self.logger.error(
                "Could not end the failed enrichment of record %s or release its copies; "
                "leaving it for stale recovery: %s", record_id, error_text(e),
            )
        try:
            await self.event_processor.graph_provider.update_node(
                record_id,
                CollectionNames.RECORDS.value,
                {
                    "extractionStatus": ProgressStatus.IN_PROGRESS.value,
                    "processingStartedAt": get_epoch_timestamp_in_ms(),
                },
            )
        except Exception as e:
            self.logger.error("Could not hand record %s back to stale recovery: %s", record_id, error_text(e))
        return False

    async def _entities_owed(self) -> bool:
        """Whether promoted copies owe named-entity mentions (``named_entities_owed``)."""
        from app.services.featureflag.platform_settings import named_entities_owed

        return await named_entities_owed(self.event_processor.config_service)

    async def _release_queued_copies(self, record_id: str) -> dict | None:
        """Promote the QUEUED copies of a record that has just finished.

        Returns the record as read for that (None when it is gone), so a caller
        after the same terminal status write need not read it again.

        Raises when that could not be done: the copies are QUEUED with their
        messages acknowledged, and the stranded sweep skips a QUEUED row with an
        md5 and a vrid, so this record's redelivery is the only thing that can
        still release them. It takes the already-indexed path back to here.
        """
        record = await self.event_processor.graph_provider.get_document(
            record_id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        if record is None:
            self.logger.warning(f"Record {record_id} not found in database")
            return None
        indexing_status = record.get("indexingStatus")
        virtual_record_id = record.get("virtualRecordId")
        if indexing_status == ProgressStatus.COMPLETED.value or indexing_status == ProgressStatus.EMPTY.value:
            try:
                await release_queued_copies(
                    self.event_processor.graph_provider,
                    record_id,
                    record,
                    trigger=ReleaseTrigger.INDEX_END,
                    entities_owed=await self._entities_owed(),
                    steps=ReleaseSteps(
                        reconcile=self._reconcile_pending_duplicates,
                        has_copies=_no_copies,
                        arm_pending=_never_armed,
                        after_promotion=self.request_code_edge_builds_for_copies,
                        sink=getattr(self.event_processor, "sink_orchestrator", None),
                        send_next=self._send_waiting_copies,
                    ),
                )
            except QueuedCopiesNotReleasedError as e:
                raise IndexingError(
                    f"Could not release the queued copies of record {record_id}",
                    details={"record_id": record_id},
                ) from e
        elif indexing_status == ProgressStatus.ENABLE_MULTIMODAL_MODELS.value:
            # Find and trigger indexing for the next queued duplicate
            self.logger.debug(f"Current record {record_id} has status {indexing_status}, triggering next queued duplicate")
            await self._trigger_next_queued_duplicate(record_id, virtual_record_id, run_md5=record.get("md5Checksum"))
        elif indexing_status == ProgressStatus.FAILED.value:
            # A refusal settled without raising: the next copy gets its own turn and its own admission decision. A
            # handoff that fails leaves the copies QUEUED, not FAILED: with this twin failed, the stranded sweep sends them.
            # With the sweep off nothing would, so they are failed as before, where a reindex can see them.
            await self._send_next_waiting_copy(record_id, virtual_record_id, record.get("md5Checksum"))
        return record

    async def _send_next_waiting_copy(self, record_id: str, virtual_record_id: str | None, run_md5: str | None) -> None:
        await self._trigger_next_queued_duplicate(
            record_id, virtual_record_id, run_md5=run_md5,
            fail_copies_on_error=messaging_env.stranded_record_republish_after_seconds <= 0,
        )

    async def _send_waiting_copies(self, record_id: str, virtual_record_id: str | None, run_md5: str | None) -> None:
        """The finished record hands its result to no copy. The next copy's run does it for the rest, or the stranded sweep sends them. With the
        sweep off they are all sent now: should the next one be deleted or saved again meanwhile, nothing would send the rest."""
        sweep_off = messaging_env.stranded_record_republish_after_seconds <= 0
        await self._trigger_next_queued_duplicate(
            record_id, virtual_record_id, run_md5=run_md5, fail_copies_on_error=sweep_off, every=sweep_off,
        )

    async def _publish_code_edges_event(
        self, *, org_id: str, connector_id: str, record_group_id: str
    ) -> None:
        await run_on_loop(
            self._producer_loop,
            self.producer.send_event(
                topic=Topic.CODE_GRAPH_EVENTS.value,
                event_type=EventTypes.BUILD_CODE_EDGES.value,
                payload={
                    "orgId": org_id,
                    "connectorId": connector_id,
                    "recordGroupId": record_group_id,
                },
                key=record_group_id,
            ),
        )

    async def _request_code_edge_build_if_repo_drained(
        self, record_id: str | None, record: dict | None = None, *, final: dict | None = None
    ) -> None:
        """Ask for this repo's edge build once its records stop arriving.

        ``final`` is the record as read after its terminal status write (``_release_queued_copies``); it stands in for the
        re-read. Never pass a copy read before that write.

        Never raises. This runs on the way out of a record that has already
        reached a terminal state, and a repo whose edges are late is a smaller
        problem than a record reported as failed because asking went wrong.
        """
        if not record_id or self.producer is None:
            return
        # Gate on the copy already in hand before reading anything:
        # connectorName does not change between reads, so this costs every
        # non-code record on the platform nothing. The re-read below is still
        # needed for the ones that pass, because on the failure path that copy
        # predates the status write that made the record terminal.
        if record is not None and not edge_build_trigger.is_code_record(record):
            return
        try:
            if final is None:
                final = await self.event_processor.graph_provider.get_document(
                    record_id, CollectionNames.RECORDS.value
                )
            scope = edge_build_trigger.publishable_scope(final)
            if scope is None:
                return
            await self._ask_for_code_edge_build(*scope)
        except Exception as exc:
            await self._edge_request_failed(
                exc, "Failed to request a code edge build after record %s", record_id
            )

    async def request_code_edge_builds_for_copies(
        self, record_id: str, virtual_record_id: str | None, copy_ids: list[str] | None = None
    ) -> None:
        """A promoted copy can be the last file of its own repo (a fork, a
        mirror), and its promotion is the only status change it gets (R-5).

        ``copy_ids``: the copies, when the caller knows them. A copy that took EMPTY or a failure keeps its own
        virtual record, so ``virtual_record_id`` does not lead to it.

        Never raises, like ``_request_code_edge_build_if_repo_drained``.
        """
        if not (copy_ids or virtual_record_id) or self.producer is None:
            return
        graph_provider = self.event_processor.graph_provider
        try:
            keys = copy_ids if copy_ids is not None else await graph_provider.get_records_by_virtual_record_id(virtual_record_id) or []
            scopes = set()
            keys = [key for key in keys if key and key != record_id]
            for start in range(0, len(keys), COPY_READS_AT_ONCE):
                for copy in await asyncio.gather(*(
                    graph_provider.get_document(key, CollectionNames.RECORDS.value) for key in keys[start:start + COPY_READS_AT_ONCE]
                )):
                    scope = edge_build_trigger.publishable_scope(copy)
                    if scope is not None:
                        scopes.add(scope)
        except Exception as exc:
            await self._edge_request_failed(
                exc, "Failed to request code edge builds for the copies of record %s", record_id
            )
            return
        # One repo's failed request must not keep the others from being marked.
        for scope in scopes:
            try:
                await self._ask_for_code_edge_build(*scope)
            except Exception as exc:
                await self._edge_request_failed(
                    exc, "Failed to request a code edge build for record group %s, a copy of record %s",
                    scope[2], record_id,
                )

    async def _edge_request_failed(self, exc: Exception, message: str, *args: object) -> None:
        """The first failure since the last success is logged with its traceback,
        the rest at debug. The request is already marked on the sync point, so
        the reconciler builds it once the outage ends."""
        self._edge_request_failures += 1
        if self._edge_request_failures == 1:
            self.logger.exception(message + "; later failures are counted until one succeeds",
                                  *args)
        else:
            self.logger.debug(message, *args, exc_info=True)
        if self._is_redis_connection_error(exc):
            await self._discard_redis()

    def _edge_request_succeeded(self) -> None:
        if self._edge_request_failures:
            self.logger.warning(
                "Code edge build requests are going through again after %d failed; "
                "the reconciler builds the repos they were for",
                self._edge_request_failures,
            )
            self._edge_request_failures = 0

    async def _hand_over_shared_copy(self, payload: dict, org_id: str | None) -> None:
        """The deleted record may be the one its shared content is filed under;
        that copy moves under a record that still holds it.

        Raises IndexingError so the consumer retries, then dead-letters: the
        record is already gone from the graph, so nothing else would move the
        copy, and every step of the delete is idempotent.
        """
        connector_id = payload.get("connectorId")
        virtual_record_id = payload.get("virtualRecordId")
        if not (org_id and connector_id and virtual_record_id):
            return
        helper = StorageCleanupHelper(
            self.logger, self.event_processor.graph_provider, self.config_service
        )
        record_id = payload.get("recordId")
        try:
            await helper.hand_over_after_record_delete(
                org_id, connector_id, virtual_record_id, deleted_record_id=record_id
            )
        except Exception as e:
            raise IndexingError(
                f"Deleted record {record_id}: the content it shared with other records could "
                "not be moved under a record that still holds it",
                record_id=record_id,
                details={"org_id": org_id, "virtual_record_id": virtual_record_id},
            ) from e
        finally:
            await helper.close()

    async def _superseded_delete(self, record_id: str) -> bool:
        """Whether this ``deleteRecord`` is for an earlier life of an id that is live again.

        A purged id can be pushed again under the same key, and the purge's event can arrive after that. The
        record's own lease (every event of one record runs under ``record:<id>``) keeps an index run of the new
        life from writing between this read and the deletes the answer allows. A row that is gone or in the trash
        is the ordinary delete. A live row is read twice, ``EMPTY_CONFIRM_DELAY_SECONDS`` apart, because a read
        that lags the purge shows the deleted row as live. A failed read raises: the event is redelivered, and
        nothing keyed by the id has been touched.
        """
        graph = self.event_processor.graph_provider
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(EMPTY_CONFIRM_DELAY_SECONDS)
            row = await graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
            if row is None or not is_live_record(row):
                return False
        platform_events.emit("record.delete_guard.applied", outcome="skipped_live")
        self.logger.info("deleteRecord %s is for an earlier life of a record that is live again; its id-keyed data is kept", record_id)
        return True
    async def _deindex_record(self, record_id: str, payload: dict) -> None:
        """Remove the index of a record an indexing filter now leaves out; the record itself, and its title point, stay.

        Only while the record is still AUTO_INDEX_OFF: a later save that turned indexing back on wins. Unlike a delete
        there is no code edge build or hand-over of shared content, since the record is still there.
        """
        from app.modules.indexing.unindex import unindex_record

        record_doc = await self.event_processor.graph_provider.get_document(
            record_id, CollectionNames.RECORDS.value, raise_on_error=True
        )
        # A custom source says by its content: with none left, a run that was under way must not keep the record
        # searchable, whatever status it wrote since.
        by_content = bool(record_doc) and follows_its_content(record_doc.get("connectorName"))
        emptied = by_content and not record_doc.get("storageDocumentId")
        if by_content and not emptied and await clean_up_replaced_copy(
            self.event_processor.graph_provider, record_id, self._unindex_as_stored,
        ):
            return
        if not record_doc or record_doc.get("isDeleted") or not (
            emptied or record_doc.get("indexingStatus") == ProgressStatus.AUTO_INDEX_OFF.value
        ):
            self.logger.info("deindexRecord %s: the record is gone or indexed again; nothing to remove", record_id)
            return
        if emptied and not await remove_from_search(self.event_processor.graph_provider, record_id):
            self.logger.info("deindexRecord %s: the record has content again; nothing to remove", record_id)
            return
        await unindex_record(
            record_doc, record_doc.get("orgId") or payload.get("orgId"),
            processor=self.event_processor.processor, logger=self.logger,
            fallback_vrid=payload.get("virtualRecordId"),
        )

    async def _unindex_as_stored(self, record: Mapping[str, Any], org_id: str) -> None:
        from app.modules.indexing.unindex import unindex_record

        await unindex_record(record, org_id, processor=self.event_processor.processor, logger=self.logger)

    async def _clean_up_replaced_copy(self, record_id: str, record: Mapping[str, Any] | None) -> None:
        """At the end of a run, which has hidden the text already. A failure is only logged: the recovery pass sends the
        record a ``deindexRecord`` until it is done."""
        if not follows_its_content((record or {}).get("connectorName")):
            return
        try:
            await clean_up_replaced_copy(self.event_processor.graph_provider, record_id, self._unindex_as_stored)
        except Exception as exc:
            log_failure(self.logger, "index.replaced_copy_not_cleaned_up", exc, include_error_text=False, record_id=record_id)

    async def _request_code_edge_build_for_deleted(self, payload: dict) -> None:
        """A deleted code file changes the repo's graph too.

        The record is gone by the time its delete event is handled, so the
        repo comes from the event itself. Never raises, for the same reason as
        ``_request_code_edge_build_if_repo_drained``.
        """
        if self.producer is None or not edge_build_trigger.is_code_record(payload):
            return
        scope = (payload.get("orgId"), payload.get("connectorId"), payload.get("recordGroupId"))
        if not all(isinstance(value, str) and value for value in scope):
            return
        try:
            # The connector kept the names the file defined before deleting it,
            # and an incremental build re-resolves the files referencing them.
            # Without those names it cannot find the files that called into the
            # deleted one, so they would keep their old bindings: build in full.
            try:
                full = not await deleted_files.was_remembered(
                    self.event_processor.graph_provider, scope[0], payload.get("recordId") or "",
                )
            except Exception:
                full = True
            await self._ask_for_code_edge_build(*scope, full=full)
        except Exception as exc:
            await self._edge_request_failed(
                exc, "Failed to request a code edge build after deleting record %s",
                payload.get("recordId"),
            )

    async def _ask_for_code_edge_build(
        self, org_id: str, connector_id: str, record_group_id: str, *, full: bool = False
    ) -> None:
        if not code_graph_switch.CODE_GRAPH_ENABLED:
            return
        graph_provider = self.event_processor.graph_provider
        store = BuildStateStore(graph_provider, self.logger)
        if full:
            # Before the drain check: the build this owes is the one that runs
            # when the repo's other records finish, which asks only for an
            # incremental one.
            await store.request_full(org_id, connector_id, record_group_id)
        if await edge_build_trigger.group_has_unfinished_records(
            graph_provider, org_id, record_group_id
        ):
            return

        state = await store.read_or_empty(org_id, record_group_id)
        now_ms = int(time.time() * 1000)
        # The mark comes first and is written every time: only the publish is
        # deduplicated. A request inside the dedupe window, or one made while
        # Redis is down, used to leave nothing behind, and the reconciler only
        # sweeps repos carrying this mark. The fresh request id is what tells a
        # build that is already running that it was asked again.
        await store.mark_requested(org_id, connector_id, record_group_id, now_ms)
        redis = await self._redis_client()
        # Only a pending request older than the window, presumed lost, gets
        # past a lost claim.
        claimed = await edge_build_trigger.claim_publish(redis, org_id, record_group_id)
        if not claimed and not request_is_stale(state, now_ms) \
                and not claimed_build_already_ran(state, now_ms):
            self._edge_request_succeeded()
            return
        await self._publish_code_edges_event(
            org_id=org_id,
            connector_id=connector_id,
            record_group_id=record_group_id,
        )
        self._edge_request_succeeded()
        self.logger.info(
            "Requested code edge build for org=%s record_group=%s",
            org_id,
            record_group_id,
        )

    async def _parked_while_off_on_manual(self, record: dict, payload: dict) -> bool:
        """Whether a record parked while its connector was off belongs to a connector with manual indexing on. Unknown
        is not "auto" while the stranded sweep can send the record again once the mode reads; with the sweep off nothing
        would (the turn-on re-queue marks the record QUEUED after it publishes), so it is indexed as before. An event the
        turn-on sent because it could not read the mode (sweep off) is indexed too: held now, it would stay QUEUED."""
        connector_id = gating_connector_id(record)
        if (
            payload.get("indexingModeUnread") is True
            or record.get("reason") != CONNECTOR_OFF or connector_id is None
            or record.get("indexingStatus") != ProgressStatus.AUTO_INDEX_OFF.value
        ):
            return False
        try:
            return await manual_indexing_on(self.config_service, connector_id)
        except Exception as e:
            hold = messaging_env.stranded_record_republish_after_seconds > 0
            self.logger.warning(
                "Could not read the indexing mode of connector %s (%s): %s",
                connector_id, "left for the stranded sweep" if hold else "indexing the record", error_text(e),
            )
            return hold

    async def _trigger_next_queued_duplicate(
        self, record_id: str, virtual_record_id, *, run_md5: str | None, fail_copies_on_error: bool = True, every: bool = False,
    ) -> None:
        try:
            self.logger.debug(f"Looking for next queued duplicate for record {record_id}")

            # None means "nothing is waiting behind this record", and the
            # method returns without publishing anything. A failed read gave
            # the same answer, and nothing else ever looks again: the queued
            # duplicates keep that status with no event left to move them.
            # Raising reaches the handler below, which marks them FAILED --
            # visible, and recoverable by a reindex.
            next_queued_record = await self.event_processor.graph_provider.find_next_queued_duplicate(
                record_id, raise_on_error=True
            )

            if not next_queued_record:
                self.logger.debug(f"No queued duplicates found for record {record_id}")
                return

            next_record_id = next_queued_record.get("_key")
            self.logger.debug(f"Found queued duplicate: {next_record_id}, triggering indexing")

            file_record = None
            if next_queued_record.get("recordType") == RecordTypes.FILE.value:
                file_record = await self.event_processor.graph_provider.get_document(
                    next_record_id, CollectionNames.FILES.value
                )

            payload = await self.event_processor.graph_provider._create_reindex_event_payload(
                next_queued_record,
                file_record,
            )

            if not await self._publish_reindex_event(str(next_record_id), payload):
                raise IndexingError("The message broker did not accept the next copy's run", details={"record_id": next_record_id})

            self.logger.info(f"Successfully triggered indexing for queued duplicate: {next_record_id}")
            if every:
                same = {**{name: next_queued_record[name] for name in ("orgId", "md5Checksum")}, "indexingStatus": ProgressStatus.QUEUED.value}
                for copy in await self.event_processor.graph_provider.get_nodes_by_filters(CollectionNames.RECORDS.value, same, raise_on_error=True):
                    if copy["_key"] != next_record_id and is_live_record(copy) and not copy.get("refreshIntentId"):
                        await self._send_for_its_own_run(copy["_key"], copy)

        except Exception as e:
            self.logger.warning(f"Failed to trigger next queued duplicate: {error_text(e)}")
            if not fail_copies_on_error:
                return
            try:
                await self.event_processor.graph_provider.update_queued_duplicates_status(
                    record_id, ProgressStatus.FAILED.value, virtual_record_id, run_md5=run_md5)
            except Exception as e:
                self.logger.warning(f"Failed to update queued duplicates status: {error_text(e)}")

    async def _defer_rate_limited_record(
        self,
        exc: BaseException,
        *,
        record_id: str,
        record: dict,
        source: str | None,
    ) -> bool:
        """Put the record back in line when its source rate-limited the fetch.

        True when the record was handled: left QUEUED until the source's
        Retry-After for the stranded sweep to re-send, or, once it has waited
        longer than allowed while its connector got nothing indexed, FAILED.
        False leaves ``exc`` to the ordinary retry
        path. See ``app/modules/indexing/rate_limit_deferral.py``.

        A 429 that said its wait holds for the whole connector pauses the
        connector too, once the record is stored waiting: its other records are
        then put back in line without a fetch until the pause ends.
        """
        retry_after = rate_limit_retry_after(exc)
        if retry_after is None:
            return False
        waits_for = source_settling(exc)
        handled = await self._defer_for_rate_limit(
            retry_after, record_id=record_id, record=record, source=source, waits_for=waits_for,
        )
        if handled == "queued" and waits_for is None and connector_pause_requested(exc):
            self._connector_pauses.pause(record["connectorId"], retry_after, get_epoch_timestamp_in_ms())
        return handled is not None

    async def _defer_for_rate_limit(
        self,
        retry_after: float,
        *,
        record_id: str,
        record: dict,
        source: str | None,
        quiet: bool = False,
        waits_for: str | None = None,
    ) -> str | None:
        """Leave the record QUEUED for ``retry_after`` seconds ("queued"), or FAILED once it has
        waited too long ("failed"). None when it could not be put back in line.

        ``quiet``: the wait is a known pause of the record's connector, so its lines
        are DEBUG; the pause itself is logged once by ``ConnectorPauseGate``.
        ``waits_for``: the source is settling, not rate-limiting (``source_settling``). The
        record says so in the source's words, is counted as ``source_settling``, and its day
        counts from its own first wait: other records of its connector being indexed do not
        start it again.
        """
        max_total = messaging_env.rate_limit_defer_max_seconds
        # The stranded sweep is what sends a deferred record again; with it off
        # (or a record it does not look at) a deferral would never end.
        if (
            max_total <= 0
            or messaging_env.stranded_record_republish_after_seconds <= 0
            or record.get("origin") != OriginTypes.CONNECTOR.value
            or not record.get("connectorId")
        ):
            return None

        now = get_epoch_timestamp_in_ms()
        plan = plan_deferral(record, retry_after, now_ms=now, max_total_seconds=max_total)
        graph = self.event_processor.graph_provider
        if plan.give_up and waits_for is None and await self._connector_indexed_since(
            record["connectorId"], plan.since_ms
        ):
            # The source has been serving this connector all along; the record
            # is behind the connector's own backlog, not refused.
            self.logger.info(
                "Record %s has been rate-limited since %s while its connector kept "
                "indexing, so it is waiting its turn: its wait starts again",
                record_id, plan.since_ms,
            )
            plan = plan_deferral(
                record, retry_after, now_ms=now, max_total_seconds=max_total, new_run=True
            )
        try:
            if plan.give_up:
                reason = (
                    source_settling_gave_up(waits_for, max_total / 3600) if waits_for is not None
                    else rate_limited_gave_up(source, plan.not_before_ms, now, max_total / 3600)
                )
                if await self.__update_document_status(
                    record_id=record_id,
                    indexing_status=ProgressStatus.FAILED.value,
                    extraction_status=ProgressStatus.FAILED.value,
                    reason=reason,
                ) is None:
                    return None
                self.logger.warning(
                    "Record %s failed: its source has %s since %s and would not serve it before %s",
                    record_id, "been settling" if waits_for is not None else "rate-limited it",
                    plan.since_ms, plan.not_before_ms,
                )
                await self._trigger_next_queued_duplicate(record_id, record.get("virtualRecordId"), run_md5=record.get("md5Checksum"))
                return "failed"

            reason = (
                source_settling_will_retry(waits_for, plan.not_before_ms, now) if waits_for is not None
                else rate_limited_will_retry(source, plan.not_before_ms, now)
            )
            if not await run_copy.write_while_held(
                graph, record_id, deferral_updates(plan, reason=reason, record=record, now_ms=now),
                {"indexingStatus": record.get("indexingStatus")},  # switched off meanwhile, it must not wait for its turn again
            ):
                return None
        except run_copy.RecordLeftCopy:
            raise
        except Exception as write_exc:
            self.logger.warning(
                "Could not put rate-limited record %s back in line, so it takes the "
                "ordinary retry path: %s", record_id, error_text(write_exc),
            )
            return None
        self.logger.log(
            logging.DEBUG if quiet else logging.INFO,
            "Record %s waits %.0fs for its source (%s); it waits QUEUED and is sent again after %s",
            record_id, retry_after, "settling" if waits_for is not None else "rate limit", plan.not_before_ms,
        )
        note(
            outcome="skipped", reason="source_settling" if waits_for is not None else "rate_limited",
            end_level=logging.DEBUG if quiet else None,
        )
        return "queued"

    async def _set_aside(self, record_id: str, record: dict, payload: dict) -> bool:
        """Take a record on hold off the queue: it waits QUEUED and the stranded sweep sends it again after the hold. A hold
        can last days, and a large backlog going round in the queue meanwhile would delay everybody else's work.

        False leaves the message to wait in the queue: the sweep is off or would not send this record, the record is
        already indexed (it must stay searchable), or the event asks for more than the sweep's own event would.
        """
        status = record.get("indexingStatus")
        if (
            messaging_env.stranded_record_republish_after_seconds <= 0
            or record.get("origin") != OriginTypes.CONNECTOR.value
            or not record.get("connectorId")
            or record.get("isPlaceholder")
            or status not in (ProgressStatus.QUEUED.value, ProgressStatus.NOT_STARTED.value)
            or payload.get("stages")
            or any(value is True for name, value in payload.items() if name not in _FLAGS_OF_PLAIN_EVENTS)
        ):
            return False
        try:
            return bool(await self.event_processor.graph_provider.update_node_fields_if_match(
                record_id, CollectionNames.RECORDS.value,
                set_aside_updates(record, now_ms=get_epoch_timestamp_in_ms()), {"indexingStatus": status},
            ))
        except Exception as exc:
            log_failure(self.logger, "index.set_aside_failed", exc, level=logging.WARNING, include_error_text=False, record_id=record_id)
            return False

    async def _connector_indexed_since(self, connector_id: str, since_ms: int) -> bool:
        """Whether a record of the connector finished indexing after ``since_ms``.

        False when that cannot be read, so the record fails as it would have
        before the check, rather than waiting on an answer that never comes.
        """
        try:
            return await self.event_processor.graph_provider.has_records_indexed_since(
                connector_id, since_ms
            )
        except Exception as exc:
            self.logger.warning(
                "Could not tell whether connector %s indexed anything since %s, so a "
                "record waiting that long on its rate limit is failed: %s",
                connector_id, since_ms, error_text(exc),
            )
            return False

    async def _end_rate_limit_wait(self, record_id: str) -> None:
        """The source served the record, so its run of rate-limit waits is over."""
        try:
            await self.event_processor.graph_provider.update_node(
                record_id, CollectionNames.RECORDS.value, cleared_deferral()
            )
        except Exception as exc:
            # Left set, the fields cost at most one spare re-send by the sweep.
            self.logger.warning("Could not clear the rate-limit wait of record %s: %s", record_id, error_text(exc))

    @staticmethod
    def _blob_has_blocks(blob: dict) -> bool:
        containers = blob.get("block_containers") if isinstance(blob, dict) else None
        if not isinstance(containers, dict):
            return False
        return bool(containers.get("blocks") or containers.get("block_groups"))

    async def _still_listed(
        self, connector_id: str, document_ids: list[str]
    ) -> tuple[set[str], set[str]]:
        """(files a record still lists, files the graph could not be asked about).

        The event is published before the graph delete, so the first set is often
        all of them.
        """
        try:
            listed = await self.event_processor.graph_provider.get_uploaded_document_ids(
                connector_id, among=list(document_ids)
            )
            return set(listed), set()
        except Exception as exc:
            self.logger.warning(
                "Could not check which files of %s records still list; trying later: %s",
                connector_id, error_text(exc),
            )
            return set(), set(document_ids)

    async def _still_linked(
        self, org_id: str, document_ids: list[str]
    ) -> tuple[set[str], set[str]]:
        """(files any record or link still references, files the graph could not be asked about)."""
        try:
            with for_org(org_id, job="stored_documents_recheck"):
                linked = await self.event_processor.graph_provider.get_linked_document_ids(
                    list(document_ids), org_id=org_id
                )
            return set(linked), set()
        except Exception as exc:
            self.logger.warning(
                "Could not check which of %d files are still referenced; trying later: %s",
                len(document_ids), error_text(exc),
            )
            return set(), set(document_ids)

    async def _org_erased_or_deleted(self, org_id: str) -> bool:
        """Whether the graph says the org is erased (no node) or deleted (inactive). A failed read is not an answer."""
        try:
            org = await self.event_processor.graph_provider.get_document(
                org_id, CollectionNames.ORGS.value, raise_on_error=True
            )
        except Exception:
            return False
        return org is None or (isinstance(org, dict) and org.get("isActive") is False)

    async def _reschedule_stored_documents(
        self, payload: dict, still_listed: set[str], not_removed: set[str]
    ) -> None:
        """Put the event back for files not yet removed, without spending a delivery attempt. The others are settled: they
        leave the entry the sender saved (``owed_files``), and while that holds the rest the queue need not.

        Two reasons a file stays: a record still lists it (the event is published
        before the graph delete, which may be slow), or storage could not remove
        it. Raising would spend the few, short delivery attempts, after which the
        event is discarded, and with it the ids, the only handle on the files.
        Waiting here would hold an index permit and let another consumer claim
        the idle entry. A fresh event carries ``_retry_not_before``, which the
        consumers honour before taking a permit, until a day after the delete
        was scheduled.
        """
        now = get_epoch_timestamp_in_ms()
        scheduled_at = int(payload.get("scheduledAt") or now)
        reschedules = int(payload.get("reschedules") or 0)
        if still_listed and now - scheduled_at >= stored_documents_give_up_seconds() * 1000:
            # A file still listed a day on belongs to a record that was never deleted.
            self.logger.error(
                "Keeping %d file(s) of %s that records still list a day after their delete "
                "was scheduled: %s",
                len(still_listed), payload.get("connectorId"), sorted(still_listed),
            )
            still_listed = set()
        left = still_listed | not_removed
        held = False
        if payload.get("owedId"):
            try:
                held = await settle_owed_files(self.config_service, payload, set(payload.get("documentIds") or []) - left)
            except Exception as exc:
                # The entry stays as it was, and its files are only sent again.
                log_failure(self.logger, "owed_files.not_settled", exc, level=logging.WARNING, include_error_text=False)
        if not left or (held and reschedules >= _OWED_QUEUE_RETRIES):
            return
        # Files storage could not remove are never given up: nothing else holds their ids.
        if not self.producer:
            raise IndexingError("No messaging producer configured; cannot reschedule stored-file removal")
        await self.producer.send_event(
            topic=Topic.RECORD_EVENTS.value,
            event_type=EventTypes.DELETE_STORED_DOCUMENTS.value,
            payload={
                **{k: v for k, v in payload.items() if k != "_retry_tracking_id"},
                "documentIds": sorted(left),
                "scheduledAt": scheduled_at,
                "reschedules": reschedules + 1,
                "_retry_not_before": time.time() + stored_documents_retry_delay_seconds(reschedules),
            },
            # One key per scheduled removal, not per connector: where messages of a key are delivered in order, a waiting
            # one holds back those behind it. Removals scheduled together share the time, but no file.
            key=f"{payload.get('connectorId')}:{scheduled_at}:{min(left)}",
        )

    async def _org_ids_to_sweep(self) -> list[str]:
        """The organisations whose retired-epoch points the cleanup's tail removes.

        A store deletes for one organisation at a time. When the event runs bound to an organisation, that one;
        otherwise every one the graph lists. A listing that fails leaves the sweep to the end of each organisation's
        next record, which runs it too.
        """
        try:
            try:
                bound = current_or_system().org_id
            except MissingOrgContext:
                bound = None
            if bound:
                return [bound]
            with system("epoch_sweep_orgs"):
                orgs = await self.event_processor.graph_provider.get_all_orgs(active=False, raise_on_error=True) or []
        except Exception:
            self.logger.warning("Could not list the organisations to sweep retired epochs for", exc_info=True)
            return []
        return [str(o.get("_key") or o.get("id")) for o in orgs if o.get("_key") or o.get("id")]

    async def _forget_precision_state(self) -> None:
        """After the drop: release the pins of collections that are gone (orphans) and recompute the verdict now.

        The pin of every collection the cleanup dropped was released with its vectors. A pin over a collection that
        still exists stays: it describes vectors that are still there.

        Without the recompute, a process would keep handing events back for up to a poll period after the
        indexes it was waiting on are gone.
        """
        try:
            registry = self.event_processor.processor.indexing_pipeline.collection_registry
            await registry.release_orphan_pins()
            await registry.sweep_dead_epochs(await self._org_ids_to_sweep())
        except Exception:
            # Raised: the consumer's index.end writes the failure once.
            self.logger.debug("Could not release the weight-precision pins of collections that are gone", exc_info=True)
            raise
        verdict = active_verdict()
        if verdict is not None:
            verdict.clear()
            await verdict.refresh()

    async def _delete_vector_collection(self, payload: dict | None = None) -> AsyncGenerator[PipelineEvent, None]:
        # The cleanup job polls for a phase and otherwise waits out its whole
        # deadline, so every exit from here must publish one — a failure
        # included — rather than let the job time out with no explanation.
        check_only = bool((payload or {}).get("checkOnly"))
        refused: Exception | None = None
        try:
            if check_only:
                await self._check_managed_collections()
            else:
                await self._recreate_managed_collections()
                await self._forget_precision_state()
        except Exception as exc:
            await mark_cleanup_phase(
                self.config_service, PHASE_FAILED, logger=self.logger
            )
            if not check_only:
                raise
            refused = exc
        else:
            await mark_cleanup_phase(self.config_service, PHASE_CHECKED if check_only else PHASE_READY, logger=self.logger)
        if refused is not None:
            # Answered: a redelivery would only write over the phase of a later cleanup.
            self.logger.error("The search index cannot be dropped: %s", error_text(refused), exc_info=refused)
        yield PipelineEvent(
            event=IndexingEvent.PARSING_COMPLETE,
            data=PipelineEventData(record_id="delete_vector_collection"),
        )
        yield PipelineEvent(
            event=IndexingEvent.INDEXING_COMPLETE,
            data=PipelineEventData(record_id="delete_vector_collection"),
        )

    async def _recreate_managed_collections(self) -> list[str]:
        """Drop and rebuild every records collection the registry manages, and reset the entity index.

        The entity index is not a records collection: it is a projection of the graph that
        ``EntityVectorStore`` keeps on the current model by itself. It holds embedding vectors of the
        weight precision it was written with, so it is dropped and created empty here, with its pin, and the
        entity index rebuild (which reads the new collection as one it has not filled) projects the graph
        into it again, as it does after a model change.

        The embedding dimension is re-derived from the *live* model rather
        than the manifest, because this event fires precisely when the model
        has changed — the manifest still records the outgoing model's width.
        Only when the model does not answer is the recorded width used: a model that
        is gone must not stop the cleanup that has to run before another is chosen.
        """
        embedding_size, model_name = await self._rebuild_model()
        registry = self.event_processor.processor.indexing_pipeline.collection_registry
        reset_strategy_cache()
        current = await resolve_persisted_strategy_name(self.config_service, self.logger)
        recreated = await registry.recreate_records_collections(
            embedding_size, current_strategy=current, embedding_model=model_name,
        )
        # A rebuild is also the supported way to change the strategy, and the
        # resolved one is memoised per process. Without this the collections
        # are rebuilt but every later resolution still uses the outgoing
        # strategy's names until the service restarts.
        reset_strategy_cache()
        entity_store = self._entity_vector_store()
        if entity_store is not None and embedding_size is not None:
            # Without a model it cannot be created again; the entity store does that itself once another model is chosen.
            await entity_store.reset_collection()
        self.logger.info(
            "Recreated %d records collection(s) at dimension %s: %s",
            len(recreated),
            embedding_size or "recorded for each",
            recreated,
        )
        return recreated

    async def _check_managed_collections(self) -> None:
        """Raise what would stop ``_recreate_managed_collections`` before it drops anything; changes nothing."""
        embedding_size, _ = await self._rebuild_model()
        await self.event_processor.processor.indexing_pipeline.collection_registry.check_records_rebuild(embedding_size)
        reset_strategy_cache()
        await resolve_persisted_strategy_name(self.config_service, self.logger)

    async def _rebuild_model(self) -> tuple[int | None, str | None]:
        """Vector size and name of the configured embedding model; ``(None, None)`` when it does not answer."""
        sink = getattr(self.event_processor, "sink_orchestrator", None)
        vector_store = getattr(sink, "vector_store", None) if sink is not None else None
        if vector_store is None:
            # Nothing here recovers on redelivery — an unconfigured vector
            # store is the same on the next attempt.
            raise IndexingError("Vector store is not configured; cannot drop the records collection")

        try:
            await vector_store.get_embedding_model_instance()
            # That client may date from before the model went away: ask the model itself.
            await vector_store.ask_embedding_model()
        except Exception as exc:
            self.logger.warning(
                "The embedding model does not answer (%s); the search index is recreated at the vector size recorded for it",
                error_text(exc),
            )
            return None, None
        if not vector_store.embedding_size:
            raise IndexingError(
                "Could not resolve the embedding dimension; refusing to recreate "
                "collections without knowing their vector width"
            )
        return vector_store.embedding_size, vector_store.model_name

    async def _index_from_blob(
        self,
        record_id: str,
        record: dict,
        payload: dict,
        virtual_record_id: str | None,
        event_type: str,
    ) -> AsyncGenerator[PipelineEvent, None]:
        org_id = payload.get("orgId") or record.get("orgId") or ""
        extraction_status = record.get("extractionStatus", ProgressStatus.NOT_STARTED.value)

        async def _fail(reason: str, *, skip_reason: str | None = None) -> AsyncGenerator[PipelineEvent, None]:
            await self.__update_document_status(
                record_id=record_id,
                indexing_status=ProgressStatus.FAILED.value,
                extraction_status=extraction_status,
                reason=reason,
            )
            if skip_reason is not None:
                note(outcome="skipped", reason=skip_reason)  # only once the status is written
            yield PipelineEvent(
                event=IndexingEvent.PARSING_COMPLETE,
                data=PipelineEventData(record_id=record_id),
            )
            yield PipelineEvent(
                event=IndexingEvent.INDEXING_COMPLETE,
                data=PipelineEventData(record_id=record_id),
            )

        if not virtual_record_id:
            # Not a failure: no virtualRecordId means the record was never
            # indexed, so there is nothing in blob to re-embed. A vector-only
            # reindex re-embeds what is already indexed — it deliberately does
            # not download or parse sources — so such a record is simply out of
            # scope. Marking it FAILED would misreport a healthy record, never
            # succeed on retry, and overwrite whatever status it actually had.
            note(outcome="skipped", reason="no_virtual_record_id")
            self.logger.debug(
                "Skipping vector-only reindex for record %s: no virtualRecordId, "
                "so it has never been indexed and has nothing to rebuild from",
                record_id,
            )
            yield PipelineEvent(
                event=IndexingEvent.PARSING_COMPLETE,
                data=PipelineEventData(record_id=record_id),
            )
            yield PipelineEvent(
                event=IndexingEvent.INDEXING_COMPLETE,
                data=PipelineEventData(record_id=record_id),
            )
            return

        if record.get("reason") == GENERATED_SYMBOLS_ONLY:
            # Generated code indexed for navigation only has no vectors to rebuild: its stored blocks must not be embedded now.
            note(outcome="skipped", reason="symbols_only")
            status = record.get("indexingStatus")
            if status != ProgressStatus.COMPLETED.value:
                # The rebuild reset it to NOT_STARTED (the reason kept): settle it again, unless a newer run or a new revision
                # (which keeps the status and brings its own event) has changed it since.
                await self.event_processor.graph_provider.update_node_fields_if_match(
                    record_id, CollectionNames.RECORDS.value, {"indexingStatus": ProgressStatus.COMPLETED.value},
                    {
                        "indexingStatus": status,
                        "externalRevisionId": record.get("externalRevisionId"),
                        "virtualRecordId": record.get("virtualRecordId"),
                        "contentRev": record.get("contentRev"),
                    },
                )
            yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
            yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
            return

        sink = getattr(self.event_processor, "sink_orchestrator", None)
        if sink is None:
            # A service-level misconfiguration, not a bad record. _fail would
            # brand this record FAILED and acknowledge the message, so a wiring
            # problem would silently burn every record it touched.
            raise IndexingError(
                "Sink orchestrator is not configured; cannot reindex from blob"
            )

        try:
            blob = await sink.blob_storage.get_record_from_storage(
                virtual_record_id, org_id
            )
        except Exception as exc:
            # _fail writes FAILED and yields both completion events, so the
            # broker counts the message as handled and nothing retries it. A
            # storage timeout or 5xx would therefore burn every record it
            # touched for the whole rebuild. Re-raise instead and let the
            # consumer redeliver under its capped-attempt policy, which
            # dead-letters only if the outage outlasts the retries.
            if (
                MessageErrorClassifier.classify_by_exception(exc)
                == MessageErrorType.TRANSIENT
            ):
                raise
            log_failure(
                self.logger, "index.blob_read_failed", exc, level=logging.WARNING,
                include_error_text=not quotes_content(exc),
            )
            async for event in _fail(STORED_CONTENT_MISSING, skip_reason="stored_content_missing"):
                yield event
            return

        if not blob or not self._blob_has_blocks(blob):
            async for event in _fail(STORED_CONTENT_DAMAGED):
                yield event
            return

        finishes = await may_finish_on(self.event_processor.graph_provider, virtual_record_id, record_id, blob, record)
        # Everything that can fail deterministically happens before the delete.
        # _blob_has_blocks only checks the container is non-empty, so a malformed
        # block still raises here — and a validation error classifies TERMINAL,
        # which after the delete would acknowledge a record whose vectors are
        # already gone and never revisit it.
        try:
            if blob.get("md5_hash"):
                # Nothing is hashed here. The record may already have the checksum of newer content than the stored blocks,
                # so the checksum stored with them is the one of what this run indexes.
                note_run_checksum(record_id, blob["md5_hash"])
            record_obj = convert_record_dict_to_record(record)
            record_obj.virtual_record_id = virtual_record_id
            record_obj.block_containers = BlocksContainer.model_validate(
                blob["block_containers"]
            )
            raw_semantic = blob.get("semantic_metadata")
            if raw_semantic:
                record_obj.semantic_metadata = SemanticMetadata.model_validate(
                    raw_semantic
                )
            # The stored blocks were read the way the blob record says; the graph document may still carry an older parse's flag.
            stamp_parse_outcome(record_obj, whole_document_ocr=blob.get("is_vlm_ocr_processed") is True)
            ctx = TransformContext(
                record=record_obj,
                settings={"skip_blob": True},
                event_type=event_type,
                # The stored blocks are reused, so the copy is the one its identity describes; its COMPLETED write
                # re-stamps that identity instead of leaving it stale.
                parser_identity=parser_identity.known_identity(record),
                parser_identity_source=str(record.get(parser_identity.IDENTITY_SOURCE_FIELD) or parser_identity.SOURCE_PARSED),
            )
            ctx.settings.update({POINTS_ONLY: not finishes, UNCHANGED_SINCE: compared_state(record)})
        except Exception:
            # Terminal by nature — the same blob parses the same way next time —
            # and safe to mark FAILED because the old vectors are still intact.
            self.logger.exception(
                "Vector-only reindex could not build blocks for record %s", record_id
            )
            async for event in _fail(STORED_CONTENT_DAMAGED):
                yield event
            return

        # Unconditional: bulk_delete_embeddings only deletes when the VRID has no
        # remaining graph record, which is never true on a re-embed, so it would
        # leave the old points in place and the upsert below would duplicate them.
        # Scoped to this record's own collection — the same VRID can be indexed
        # from another connector, and re-embedding one must not wipe the other.
        await self.event_processor.processor.indexing_pipeline.delete_points_for_virtual_record(
            virtual_record_id,
            RecordContext.from_record(record_obj, record_obj.org_id),
        )

        try:
            await sink.index(ctx)
            # The stored extraction rebuilds the record's named entities and their
            # vector points too, so a re-embed never drops them or calls a model.
            await sink.reproject_named_entities(ctx, content_rev=record.get("contentRev"))
            if not finishes:
                # The points of the earlier content are back and serve until the record's own run, which reads the file, has ended.
                await self._switch_off_again(record_id, record)
                await self._send_for_its_own_run(record_id, record)
        except Exception:
            # Past the point of no return: the old points are gone, so the only
            # way back to a searchable record is a successful re-run. _fail would
            # acknowledge the message and end that possibility, so every failure
            # here is re-raised regardless of classification — the content was
            # already validated above, which leaves infrastructure as the likely
            # cause and that is worth retrying. A genuinely terminal error just
            # exhausts its attempts and lands on the same FAILED status.
            raise

        yield PipelineEvent(
            event=IndexingEvent.PARSING_COMPLETE,
            data=PipelineEventData(record_id=record_id),
        )
        yield PipelineEvent(
            event=IndexingEvent.INDEXING_COMPLETE,
            data=PipelineEventData(record_id=record_id),
        )

    async def _settle_refresh_intent(
        self, event_type: str, payload: dict, record: dict, record_id: str, *, parse_now: bool,
    ) -> RefreshRun | None:
        """Decide whether this delivery is a Force-reindex refresh, and store the request it carries (``refresh_intent``).

        * An event that asks for a refresh and names no request (an older producer, an internal sender) has its request
          stored now (``REFRESH_INTENT_WRITE``), before any hand-back, so a lost hand-back leaves it on the record.
        * An event rebuilt from a request that has since been served is demoted to a plain event.
        * Any other full record event for a record that holds a live request runs as that refresh. The payload is changed
          in place, so a re-queued copy of it is the same refresh and says where it came from.

        Returns None for an event a request does not apply to (a stage re-run, a vector rebuild, a parse-now, a delete).
        """
        stages = payload.get("stages")
        if (
            event_type not in _FULL_RECORD_EVENTS or parse_now or payload.get("vectorDbOnly") or payload.get("firstUse")
            or (isinstance(stages, list) and stages)
        ):
            return None
        now_ms = get_epoch_timestamp_in_ms()
        stored = refresh_intent.live_intent(record, now_ms)
        sent_as_refresh = paid_cache_run.refresh_requested(payload)
        stamped = payload.get(refresh_intent.PAYLOAD_ID_KEY)
        stamped = stamped if isinstance(stamped, str) and stamped else None
        if paid_cache_run.refresh_requested(payload) and stamped is None and refresh_intent.write_enabled() and _event_org(record, payload):
            candidate = str(
                payload.get(replay_set.DELIVERY_ID_KEY) or payload.get(replay_set.EVENT_ID_KEY) or uuid.uuid4().hex
            )
            if stored is None:
                # The id that is on the record afterwards: this delivery's, or the one that won a race for it (then this delivery
                # refreshes under that one, which is the request that will be cleared). None when the record is gone.
                landed = await self._store_intent(record_id, record, candidate, now_ms)
                stored = landed
                candidate = landed or candidate
            payload[refresh_intent.PAYLOAD_ID_KEY] = stamped = candidate
        if payload.get(refresh_intent.FROM_INTENT_KEY) is True and (stored is None or stamped != stored):
            # Built from a request that has been served (or replaced) since: it was satisfied meanwhile.
            for key in _INTENT_PAYLOAD_KEYS:
                payload.pop(key, None)
            stamped = None
            platform_events.emit("record.refresh_intent.changed", change="demoted")
        superseded: tuple[str, ...] = ()
        if (
            paid_cache_run.refresh_requested(payload) and payload.get(refresh_intent.FROM_INTENT_KEY) is not True
            and stamped is not None and stored is not None and stamped != stored
        ):
            # A retry of an older refresh that finds a newer request on the record: it runs as the newer one (its token keys the
            # purge and the paid results, so nothing paid for before that request is reused), and the older id is done with it.
            superseded = (stamped,)
            payload.update(refresh_intent.intent_flags(stored, from_intent=True))
            stamped = stored
        if stored is not None and not paid_cache_run.refresh_requested(payload):
            payload.update(refresh_intent.intent_flags(stored, from_intent=True))
            payload[refresh_intent.ADOPTED_KEY] = True       # rides every hand-back: the update's own work stays owed
            stamped = stored
        refresh = paid_cache_run.refresh_requested(payload)
        return RefreshRun(
            seen=stored if refresh else None, intent_id=stamped if refresh else None, refresh=refresh,
            superseded=superseded, adopted=refresh and (not sent_as_refresh or payload.get(refresh_intent.ADOPTED_KEY) is True), id_at_start=(refresh_intent.stored_intent(record) or (None,))[0],
        )

    async def _store_intent(self, record_id: str, record: dict, intent_id: str, now_ms: int) -> str | None:
        """Write the request on a record that holds none (or an expired one). A lost race re-reads once; a failure raises,
        so the event is retried like a failed purge. Returns the id the record holds afterwards: this delivery's when its write landed, the live request that won the race, or
        None when the record is gone."""
        graph = self.event_processor.graph_provider
        expected = record.get(refresh_intent.ID_FIELD)
        for _ in range(2):
            if await graph.update_node_fields_if_match(
                record_id, CollectionNames.RECORDS.value, refresh_intent.intent_fields(intent_id, now_ms),
                {refresh_intent.ID_FIELD: expected},
            ):
                platform_events.emit("record.refresh_intent.changed", change="written")
                return intent_id
            latest = await graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
            if latest is None:
                return None
            winner = refresh_intent.live_intent(latest, now_ms)
            if winner is not None:
                return winner             # another request was stored meanwhile: it is the one served
            expected = (latest or {}).get(refresh_intent.ID_FIELD)
        raise IndexingError(
            f"Could not store the refresh request of record {record_id}", details={"record_id": record_id},
        )

    async def _skip_auto_index_off(self, record_id: str, record: dict) -> None:
        self.logger.debug("Skipping indexing for record %s: automatic indexing was turned off after it was queued", record_id)
        note(outcome="skipped", reason="auto_index_off")
        # The finally block releases no copies from AUTO_INDEX_OFF: a copy on a connector that indexes gets its
        # own turn, as after a refusal.
        await self._trigger_next_queued_duplicate(
            record_id, record.get("virtualRecordId"), run_md5=record.get("md5Checksum"),
            fail_copies_on_error=messaging_env.stranded_record_republish_after_seconds <= 0,
        )

    async def _release_copies_of_switched_off(self, record_id: str) -> None:
        """After a last attempt whose failure was not stored: a record switched off meanwhile gets no other delivery, so the copies
        queued behind it get their turn here. Never raises: the run's own error is on its way out."""
        try:
            record = await self.event_processor.graph_provider.get_document(
                record_id, CollectionNames.RECORDS.value, raise_on_error=True,
            )
            if record and record.get("indexingStatus") == ProgressStatus.AUTO_INDEX_OFF.value:
                await self._skip_auto_index_off(record_id, record)
        except Exception as exc:
            log_failure(
                self.logger, "index.queued_copies_release_failed", exc, level=logging.WARNING, include_error_text=False, record_id=record_id,
            )

    async def _end_request_unserved(self, record_id: str, run: RefreshRun | None) -> None:
        """The record's connector is off or gone, so no run will serve the request it holds: it ends here (as it does in the intent
        sweep and in stale recovery), and no done marker is written, because no refresh ran. Turning the connector on re-queues the
        record's parked rows as plain reindexes. Returns None: the delivery has no refresh bookkeeping left."""
        if run is not None and run.seen:
            await self._clear_intent(record_id, run.seen)

    async def _refresh_state(self, run: RefreshRun, record: dict, payload: dict) -> str:
        """``"done"`` when this request's refresh (or a newer request's) has run, ``"open"`` when it has not, ``"unavailable"`` when
        the completion markers could not be read."""
        if not run.refresh or not run.intent_id:
            return "open"
        bound = peek_org_context()
        org_id = bound.org_id if bound is not None else None
        if not org_id:
            return "open"
        if record.get(refresh_intent.DONE_ID_FIELD) == run.intent_id:
            return "done"                      # the refresh that ran last on the record was of this very request (read by every replica)
        cache = paid_cache_access.paid_cache_for(self.config_service, self.logger)
        return await cache.refresh_state(str(org_id), str(payload.get("recordId")), run.intent_id)

    async def _clear_intent(self, record_id: str, intent_id: str | None) -> bool:
        """Clear the request ``intent_id`` and only that one: a newer request on the record stays."""
        return await refresh_intent.clear_intent(self.event_processor.graph_provider, record_id, intent_id)

    async def _end_refresh_run(self, record_id: str, run: RefreshRun, payload: dict) -> None:
        """A run that has reached its end: clear the request it saw, record that its refresh has run, and hand over a request
        made while it ran. Never raises: the run's own outcome is what the broker is told."""
        try:
            bound = peek_org_context()
            org_id = bound.org_id if bound is not None else None
            graph = self.event_processor.graph_provider
            # The completion goes on the record, in the statement that clears the request (one compare-and-set on its id): every
            # replica reads the record, so a worker whose marker store is its own (Redis unreachable) still leaves the fact where the
            # others see it. The cache markers are the same fact for events of requests the record never held.
            if run.seen and await refresh_intent.clear_intent(graph, record_id, run.seen, {refresh_intent.DONE_ID_FIELD: run.seen}):
                platform_events.emit("record.refresh_intent.changed", change="cleared")
            if run.refresh and run.intent_id and org_id:
                cache = paid_cache_access.paid_cache_for(self.config_service, self.logger)
                await cache.mark_refresh_done(str(org_id), record_id, run.intent_id)
            row = await graph.get_document(record_id, CollectionNames.RECORDS.value)
            now_ms = get_epoch_timestamp_in_ms()
            waiting = refresh_intent.waiting_intent(row, now_ms, run.id_at_start) if row is not None and is_live_record(row) else None
            if waiting is None or waiting == run.seen or self.producer is None:
                return
            await self._hand_over_refresh(record_id, row or {}, waiting, now_ms)
        except Exception as exc:
            self.logger.warning(
                "Could not finish the refresh bookkeeping of record %s (%s); the request stays for the sweep",
                record_id, type(exc).__name__,
            )

    async def _hand_over_refresh(self, record_id: str, row: dict, intent_id: str, now_ms: int) -> None:
        """Send the refresh of a request made while the run that has just ended was in progress. The request's life restarts
        here (24 h from the hand-over), and its re-send counter is reset; a compare-and-set on its time keeps two handers
        (this and the sweep) from both sending it."""
        graph = self.event_processor.graph_provider
        claimed = await graph.update_node_fields_if_match(
            record_id, CollectionNames.RECORDS.value,
            {refresh_intent.AT_FIELD: now_ms, "republishCount": None},
            {refresh_intent.ID_FIELD: intent_id, refresh_intent.AT_FIELD: row.get(refresh_intent.AT_FIELD)},
        )
        if not claimed:
            return
        event_type, payload = rebuilt_record_event(
            {**row, refresh_intent.AT_FIELD: now_ms}, record_key=record_id, connector_id=str(row.get("connectorId") or ""),
        )
        payload.update(refresh_intent.intent_flags(intent_id, from_intent=True))      # the claim above made it live: say so
        await run_on_loop(
            self._producer_loop,
            self.producer.send_event(
                topic=Topic.RECORD_EVENTS.value, event_type=event_type, payload=payload, key=str(record_id),
            ),
        )
        platform_events.emit("record.refresh_intent.changed", change="followup")

    async def _begin_orphan_guard(self, record_id: str, record: dict) -> DeliveryGuard | None:
        """The delivery's existence guard: the delete markers seen now (the watermarks), the record's creation time, and a
        probe that reads the record. A run that starts under a marker confirms with the graph at its first paid call."""
        if not orphan_check_enabled():
            return None
        bound = peek_org_context()
        org_id = bound.org_id if bound is not None else None
        if not org_id:
            return None                      # the verified envelope's org only: no org, no check
        cache = paid_cache_access.paid_cache_for(self.config_service, self.logger)
        markers = await cache.read_markers(org_id, record_id)
        graph = self.event_processor.graph_provider

        async def probe() -> ProbeResult:
            doc = await graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
            if doc is None:
                return ProbeResult(found=False)
            return ProbeResult(
                found=True, live=is_live_record(doc), created=doc.get("createdAtTimestamp"), incarnation=doc.get("incarnationId"),
            )

        guard = DeliveryGuard(
            org_id=org_id, record_id=record_id,
            wm_record=markers[0] if markers else None, wm_org=markers[1] if markers else None,
            # The stamp tells a delete plus a re-upload apart for an uploaded record only: a connector that sets
            # ``created_at`` to now rewrites it on every re-sync of a live record.
            created=record.get("createdAtTimestamp") if record.get("origin") == OriginTypes.UPLOAD.value else None,
            # the record's own incarnation id, for every origin (read from the graph, never from an event payload).
            incarnation=record.get("incarnationId") if record_incarnation_write() else None,
            created_at_start=record.get("createdAtTimestamp"),
            probe=probe,
            confirm_first=bool(markers and (markers[0] or markers[1])),
            backend_of=getattr(cache, "_backend", None),
        )
        guard.mark_read()
        bind_guard(guard)
        return guard

    @staticmethod
    def _orphan_outcome(exc: BaseException, guard: DeliveryGuard | None, record_id: str) -> BaseException | None:
        """What a stop turns an error into: a hand-back when a 410's confirming read failed, the expected outcome
        ``RecordGone`` when the run served a deleted record (found by the guard's flag or the cause chain, so a parser that
        swallowed the stop and then failed differently is still drained). None: not a stop."""
        if guard is None:
            return None
        if guard.gone or is_record_gone(exc, guard):
            return exc if isinstance(exc, RecordGone) else RecordGone(record_id)
        if guard.hand_back:
            return RecordHandBack(f"{record_id}: the parsing service refused a deleted record and the record could not be read", delay_s=15.0)
        return None

    async def process_event(self, event_type: str, payload: dict) -> AsyncGenerator[PipelineEvent, None]:
        """Process record events, yielding phase completion events.

        Yields:
            Dict with 'event' key:
            - {'event': 'parsing_complete', 'data': {...}}
            - {'event': 'indexing_complete', 'data': {...}}
        """
        record_id = None
        message_id = f"{event_type}-unknown"
        error_occurred = False
        error_msg = None
        last_exception: Exception | None = None
        cancelled = False
        # Handed back to the broker for a model provider's rate-limit wait (``ProviderRateLimitRequeue``).
        handed_back = False
        precision_flipped = False
        # Handed back because the record's connector is being deleted: nothing of it is written.
        held_for_delete = False
        held_for_refresh = False
        # A same-bytes update handed back: the record is indexed and nothing of it is written.
        skip_pending = False
        record = None
        # This record run's spool file, when its download was large. Never put in ``payload``; released first
        # thing in the ``finally`` below, whatever way the run ends.
        spool_handle: SpoolHandle | None = None
        orphan_guard: DeliveryGuard | None = None
        resuming_enrichment = False
        source_name: str | None = None
        # A retry of named stages never writes the record's own statuses, even when it
        # fails: the record is already searchable and its stage state records the outcome.
        stage_redrive = False
        in_trash = False
        # A parse-now run, and whether it stores only: see parse_now_marker. A refused one is
        # drained without touching the record, like one in the trash.
        parse_now = False
        store_only = False
        parse_now_refused = False
        # The Force reindex request this delivery serves, and whether the run reached an end that serves it.
        refresh_run: RefreshRun | None = None
        run_terminal = False
        # The record's completion stamp when this delivery's run began: its final FAILED write is refused once another run
        # has changed it (compared as a value, not as a time, so clocks of different pods never meet).
        run_started_ms: int | None = None
        run_seen_done: int | None = None
        # The record as read after the success branch's terminal status write: the edge-build request reuses it.
        final_row: dict | None = None
        # Nothing of an earlier delivery's run survives into this one.
        end_run()
        end_attempt()
        end_previous_rows()
        replay_set.end_delivery()
        try:
            if not event_type:
                # A message with no event type is a producer bug: acking it
                # silently would hide that, so it still dead-letters. Raise a
                # TERMINAL-classified error rather than returning bare, which the
                # consumer reports as "Handler ended without INDEXING_COMPLETE"
                # and classifies as transient — three deliveries of something no
                # retry can fix.
                raise ProcessingError(
                    "Message has no eventType; cannot be routed",
                    details={"payload_keys": sorted(payload.keys())},
                )

            # Both vector-cleanup events come first: neither carries a record_id.
            # They are told apart by eventType and never by which payload keys
            # happen to be present — an event whose meaning flips on a missing
            # key is one serialisation quirk away from purging a whole connector.
            if event_type == EventTypes.DELETE_CONNECTOR_EMBEDDINGS.value:
                connector_id = payload.get("connectorId")
                if not connector_id:
                    # A producer bug no retry can fix: TERMINAL, so it reaches the
                    # dead-letter queue in one attempt rather than three.
                    raise ProcessingError(
                        "deleteConnectorEmbeddings carries no connectorId",
                        details={"payload_keys": sorted(payload.keys())},
                    )
                self.logger.info(f"Deleting embeddings for connector {connector_id}")
                indexing_pipeline = self.event_processor.processor.indexing_pipeline
                result = await indexing_pipeline.purge_connector(
                    DeleteContext(
                        org_id=payload.get("orgId", ""),
                        connector_id=connector_id,
                        connector_name=payload.get("connectorName"),
                    ),
                    payload.get("recordGroupIds") or [],
                )
                # Report the passes separately. The exclusive delete does the
                # overwhelming majority of the work and returns no count, so
                # collapsing this to one number logs 0 on a fully successful
                # cleanup — indistinguishable from a no-op.
                self.logger.info(
                    f"Connector {connector_id} cleanup complete: "
                    f"exclusive points deleted="
                    f"{result.get('exclusive_points_deleted', False)}, "
                    f"shared rewritten={result.get('virtual_record_ids_rewritten', 0)}, "
                    f"orphans resolved={result.get('virtual_record_ids_deleted', 0)}"
                )
                if result.get("success") is False:
                    raise IndexingError(
                        "Connector embedding cleanup did not complete",
                        details={"result": result},
                    )
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="connector_purge", count=0))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="connector_purge", count=0))
                return

            if event_type == EventTypes.DELETE_CONNECTOR_ENTITIES.value:
                await self._delete_connector_entities(payload)
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="connector_entities", count=0))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="connector_entities", count=0))
                return

            if event_type == EventTypes.BULK_DELETE_RECORDS.value:
                virtual_record_ids = payload.get("virtualRecordIds", [])
                connector_id = payload.get("connectorId")
                self.logger.info(f"Bulk deleting embeddings for {len(virtual_record_ids)} records")

                indexing_pipeline = self.event_processor.processor.indexing_pipeline
                if connector_id:
                    # Routes through the active collection strategy: a
                    # dedicated-collection strategy that confirms no other
                    # connector writes here can drop the collection outright;
                    # `single` (and any collection still shared with a live
                    # connector) falls through to the membership-aware VRID
                    # delete below, unchanged from today's behavior.
                    delete_ctx = DeleteContext(
                        org_id=payload.get("orgId", ""),
                        connector_id=connector_id,
                        connector_name=payload.get("connectorName"),
                    )
                    result = await indexing_pipeline.purge_connector_by_virtual_record_ids(
                        delete_ctx, virtual_record_ids
                    )
                else:
                    result = await indexing_pipeline.bulk_delete_embeddings(
                        virtual_record_ids, org_id=payload.get("orgId") or None
                    )

                self.logger.info(
                    f"Bulk deletion complete: {result}"
                )
                # `bulk_delete_embeddings` reports success=False when it refused
                # to proceed — no managed collection resolved, so nothing was
                # deleted and the mapping rows were deliberately kept. Yielding
                # the completion events below would ack that as done and strip
                # the only handle a later run has on those points. Raise so the
                # consumer redelivers; IndexingError classifies as transient,
                # and the refusal leaves nothing half-applied to retry over.
                # `is False` deliberately: the drop and noop results carry no
                # success key at all.
                if result.get("success") is False:
                    raise IndexingError(
                        "Bulk deletion did not complete; no managed collection "
                        "resolved, so nothing was purged",
                        details={"result": result},
                    )
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="bulk_delete", count=len(virtual_record_ids)))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="bulk_delete", count=len(virtual_record_ids)))
                return

            if event_type == EventTypes.SOFT_DELETE_RECORDS.value:
                # Nothing publishes this any more (the trash keeps vectors until the purge); kept for queued events.
                # Records moved to the trash: their vectors go, through the same
                # duplicate-safe check as a hard delete, and nothing else. The
                # mapping row, stored content, uploaded file and Mongo document
                # stay for the purge, which is also what restore needs.
                virtual_record_ids = payload.get("virtualRecordIds") or []
                result = await self.event_processor.processor.indexing_pipeline.bulk_delete_embeddings(
                    virtual_record_ids,
                    org_id=payload.get("orgId") or None,
                    keep_mapping=True,
                )
                if result.get("success") is False:
                    raise IndexingError(
                        "Trash vector cleanup did not complete; nothing was removed",
                        details={"result": result, "batchId": payload.get("batchId")},
                    )
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="soft_delete", count=len(virtual_record_ids)))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="soft_delete", count=len(virtual_record_ids)))
                return

            if event_type == EventTypes.SYNC_VECTOR_MEMBERSHIP.value:
                virtual_record_id = payload.get("virtualRecordId")
                if virtual_record_id:
                    await self.event_processor.sync_vector_membership(virtual_record_id)
                    await self._clear_membership_pending(payload.get("pendingReasonRecordId"), payload.get("priorReason"))
                yield PipelineEvent(
                    event=IndexingEvent.PARSING_COMPLETE,
                    data=PipelineEventData(record_id="sync_vector_membership"),
                )
                yield PipelineEvent(
                    event=IndexingEvent.INDEXING_COMPLETE,
                    data=PipelineEventData(record_id="sync_vector_membership"),
                )
                return

            if event_type == EventTypes.DELETE_VECTOR_COLLECTION.value:
                async for event in self._delete_vector_collection(payload):
                    yield event
                return

            if event_type == EventTypes.PURGE_PAID_RESULTS.value:
                # The org is the signed envelope's (bound by the consumer), never a field of the body; an unbound
                # message fails closed.
                purge_org, purge_record_id = current_org_id(), payload.get("recordId")
                if payload.get("scope") == ORG_SCOPE and not purge_record_id:
                    await paid_cache_access.paid_cache_for(self.config_service, self.logger).purge_org(purge_org)
                    await schedule_next_hop(self.producer, purge_org, payload, loop=self._producer_loop)
                    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=purge_org))
                    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=purge_org))
                    return
                if not purge_record_id:
                    raise ProcessingError(
                        "purgePaidResults carries no recordId",
                        details={"payload_keys": sorted(payload.keys())},
                    )
                # A storage failure raises, so the broker redelivers until the purge succeeds.
                paid_cache = paid_cache_access.paid_cache_for(self.config_service, self.logger)
                await paid_cache.purge_record(purge_org, purge_record_id)
                # A hop of the chain: it purged, and now publishes the next (signed when it is published). The
                # first hop of a record hands its later hops to the org's window when coalescing is on; any
                # doubt leaves them to the record's own chain.
                if not (
                    payload.get("hop") == 1
                    and repurge_window.coalesce_enabled()
                    and await repurge_window.coalesce_successor(
                        self.producer, purge_org, payload, store=await repurge_window.window_store_for(paid_cache),
                        loop=self._producer_loop,
                    )
                ):
                    await schedule_next_hop(self.producer, purge_org, payload, loop=self._producer_loop)
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=purge_record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=purge_record_id))
                return

            if event_type == EventTypes.PURGE_PAID_RESULTS_BATCH.value:
                # The coalesced hops of the delayed purge (paid_cache/repurge_window.py). Not behind the flag: a
                # seal or page hop already on the topic always runs. The org is the signed envelope's.
                batch_org = current_org_id()
                paid_cache = paid_cache_access.paid_cache_for(self.config_service, self.logger)
                try:
                    if payload.get("phase") == repurge_window.PHASE_SEAL:
                        await repurge_window.handle_seal(
                            self.producer, batch_org, payload, store=await repurge_window.window_store_for(paid_cache),
                            loop=self._producer_loop,
                        )
                    elif payload.get("phase") == repurge_window.PHASE_HOP:
                        await repurge_window.handle_page_hop(
                            self.producer, batch_org, payload, purge=paid_cache.purge_record, purge_many=paid_cache.purge_records,
                            loop=self._producer_loop,
                        )
                    else:
                        raise repurge_window.BatchPayloadError("purgePaidResultsBatch has no known phase")
                except repurge_window.BatchPayloadError as exc:
                    raise ProcessingError(str(exc), details={"payload_keys": sorted(payload.keys())}) from exc
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=batch_org))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=batch_org))
                return

            if event_type == EventTypes.DELETE_STORED_DOCUMENTS.value:
                org_id = payload.get("orgId")
                document_ids = payload.get("documentIds") or []
                if not org_id:
                    raise ProcessingError(
                        "deleteStoredDocuments carries no orgId",
                        details={"payload_keys": sorted(payload.keys())},
                    )
                still_listed: set[str] = set()
                unread: set[str] = set()
                connector_id = payload.get("connectorId")
                # An abandoned upload's ids came from a request body: keep a file anything in the org links to.
                if (
                    payload.get("recheck") == STORED_DOCUMENTS_RECHECK_ANY_LINK
                    or payload.get("reason") == STORED_DOCUMENTS_REASON_UPLOAD_ABANDONED
                ):
                    still_listed, unread = await self._still_linked(org_id, document_ids)
                elif connector_id:
                    still_listed, unread = await self._still_listed(connector_id, document_ids)
                    if payload.get("owedId"):
                        # Sent again for as long as it takes, so a record elsewhere may have come to use a file.
                        linked, unknown = await self._still_linked(org_id, document_ids)
                        still_listed, unread = still_listed | linked, unread | unknown
                to_purge = [d for d in document_ids if d not in still_listed and d not in unread]
                if still_listed and payload.get("reason") in _KEEP_LISTED_REASONS:
                    # These files never belonged to a delete: a record listing them is final, not a delete in flight.
                    self.logger.info(
                        "Keeping %d uploaded file(s) of %s: a record lists them after all",
                        len(still_listed), connector_id or org_id,
                    )
                    still_listed = set()
                pipeline = self.event_processor.processor.indexing_pipeline
                not_removed = set(await pipeline.purge_stored_documents(org_id, to_purge)) if to_purge else set()
                if (not_removed or unread) and await self._org_erased_or_deleted(org_id):
                    # The org's erase removes every stored file of the org, and once it ran the org's storage settings
                    # are gone too, so a retry could only fail again.
                    self.logger.info(
                        "Not retrying the removal of %d stored file(s) of org %s: the org is deleted, and its erase removes them",
                        len(not_removed | unread), org_id,
                    )
                    not_removed, unread = set(), set()
                # Neither a failed read nor a failed purge says the delete never happened,
                # so only files a record was seen to list can be given up on.
                if still_listed or not_removed or unread or payload.get("owedId"):
                    await self._reschedule_stored_documents(payload, still_listed, not_removed | unread)
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="stored_documents", count=len(document_ids)))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="stored_documents", count=len(document_ids)))
                return

            # For all other event types, require record_id
            record_id = payload.get("recordId")
            extension = payload.get("extension", "unknown")
            mime_type = payload.get("mimeType", "unknown")
            virtual_record_id = payload.get("virtualRecordId")
            message_id = f"{event_type}-{record_id}"
            parse_now = is_parse_now(event_type, payload)

            if not record_id:
                # As above: malformed payload, surfaced via the dead-letter queue
                # in one attempt rather than three.
                raise ProcessingError(
                    f"Message of type {event_type} has no recordId",
                    details={"event_type": event_type},
                )



            self.logger.debug(
                f"Processing record {record_id} with event type: {event_type}. "
                f"Virtual Record ID: {virtual_record_id} "
                f"Extension: {extension}, Mime Type: {mime_type}"
            )

            # Handle delete event - no parsing/indexing phases
            if event_type == EventTypes.DELETE_RECORD.value:
                org_id = payload.get("orgId") or None
                # Resolved before the embeddings go: they are deleted for one org, and an event
                # without its org takes it from the record. The read is non-raising; with no org
                # at all (and none bound) the delete fails closed.
                if not org_id:
                    # A failed read raises (the event is redelivered): only an answer that the record is gone
                    # may fall back to the bound org, or a graph blip would fence a live record's results.
                    record_doc = await self.event_processor.graph_provider.get_document(
                        record_id, CollectionNames.RECORDS.value, raise_on_error=True
                    )
                    org_id = (record_doc or {}).get("orgId")
                if not org_id:
                    # The verified envelope's org, when one is bound (the paid-result erasure below needs an org).
                    bound = peek_org_context()
                    org_id = bound.org_id if bound is not None else None
                await self.event_processor.processor.indexing_pipeline.bulk_delete_embeddings(
                    [virtual_record_id], org_id=org_id
                )
                # The steps below are keyed by the record id. An id that is live again (purged, then pushed under
                # the same key) belongs to a new life that this late event must not strip. The embeddings above and
                # the hand-over below are keyed by the old copy's virtualRecordId, which a re-created id does not reuse.
                if not await self._superseded_delete(record_id):
                    await self._forget_replay_set(record_id)
                    entity_store = self._entity_vector_store()
                    if entity_store is not None:
                        # delete_entity filters on orgId, so an empty one would match no point and strand the entity.
                        if org_id:
                            await entity_store.delete_entity(
                                org_id, EntityType.RECORD.value, record_id
                            )
                            await delete_unreached_taxonomy_points(
                                entity_store, self.event_processor.graph_provider, org_id, record_id,
                                payload.get("taxonomyRefs"),
                            )
                        else:
                            self.logger.warning(
                                "deleteRecord %s carries no orgId and the record is gone; "
                                "its entity point is left for reconciliation",
                                record_id,
                            )
                    if org_id:
                        # Erasure: the record's stored model outputs go with it, and a parse still running for it
                        # (the parsing service outlives the run that sent it) can store nothing more. A storage
                        # failure raises, so the broker redelivers until it succeeds (none stored is a success).
                        await paid_cache_access.paid_cache_for(self.config_service, self.logger).delete_record(org_id, record_id)
                        # Redis can lose the marker while a parse that outlived the record is still running: a
                        # durable delayed purge removes whatever such a write left. A publish failure raises.
                        await schedule_paid_repurge(self.producer, org_id, record_id, loop=self._producer_loop)
                    else:
                        self.logger.warning(
                            "deleteRecord %s carries no orgId and the record is gone; "
                            "its stored model outputs are left for the org purge",
                            record_id,
                        )
                    await self._request_code_edge_build_for_deleted(payload)
                await self._hand_over_shared_copy(payload, org_id)
                if org_id:
                    # After the hand-over, which must not wait on Node: the record's text in stored conversations goes
                    # too. A failure raises, so the broker redelivers; both steps are idempotent. Not behind the
                    # live-again guard: what the earlier life's answers quote is that life's text, which this delete
                    # removes; a citation a new life got in the meantime only loses its text, and shows as unavailable.
                    await self._redact_conversations(org_id, [record_id])
                # Yield both events since delete is complete
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            if event_type == EventTypes.DEINDEX_RECORD.value:
                await self._deindex_record(record_id, payload)
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            # Below the delete branch, which does not use `record`: a delete
            # should still drop the embeddings when the graph is unreadable
            # rather than exhaust its retries and leave them behind.
            record = await self.event_processor.graph_provider.get_document(
                record_id,
                CollectionNames.RECORDS.value,
                # None below drains the message -- the record is treated as
                # deleted and the event is gone. Without this an unreadable
                # graph gives the same answer as a deletion, so every record
                # in flight during a restart is discarded and left at QUEUED
                # with nothing to retry it.
                raise_on_error=True,
            )

            if record is None:
                # Legitimately reachable: the record can be deleted between the
                # event being published and consumed. There is nothing to index
                # and nothing to fail, so drain the message like the delete path
                # does instead of retrying it three times.
                note(outcome="skipped", reason="not_found")
                self.logger.debug(f"Record {record_id} not found in database; dropping its event")
                yield PipelineEvent(
                    event=IndexingEvent.PARSING_COMPLETE,
                    data=PipelineEventData(record_id=record_id),
                )
                yield PipelineEvent(
                    event=IndexingEvent.INDEXING_COMPLETE,
                    data=PipelineEventData(record_id=record_id),
                )
                return

            if not is_live_record(record):
                # Same as not found: indexing a record in the trash would put
                # back the vectors its delete removed. Cleared so the finally
                # block does not hand its status on to queued duplicates.
                note(outcome="skipped", reason="in_trash")
                self.logger.debug(
                    "Record %s is in the trash; dropping its %s event", record_id, event_type
                )
                in_trash = True
                record = None
                yield PipelineEvent(
                    event=IndexingEvent.PARSING_COMPLETE,
                    data=PipelineEventData(record_id=record_id),
                )
                yield PipelineEvent(
                    event=IndexingEvent.INDEXING_COMPLETE,
                    data=PipelineEventData(record_id=record_id),
                )
                return

            if is_chat_content(record):
                # A chat attachment or agent artifact is read where it was made and never indexed. Its
                # per-org connector id names no app, so a run could only fail it as a deleted connector.
                note(outcome="skipped", reason="not_indexed")
                self.logger.info("Record %s is chat content, which is not indexed; dropping its %s event", record_id, event_type)
                in_trash = True
                record = None
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            if await org_deleted(self.event_processor.graph_provider, str(record.get("orgId") or ""), cached=True):
                # The org is deleted and its erase is waiting: a run would only spend for it. Drained like a record in
                # the trash; stale-record recovery marks the record not indexed.
                note(outcome="skipped", reason="org_deleted")
                self.logger.debug("Record %s belongs to a deleted org; dropping its %s event", record_id, event_type)
                in_trash = True
                record = None
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            # A retry repeats the original message, which still holds the id from
            # before its first attempt; the record holds the one that attempt saved.
            virtual_record_id = record.get("virtualRecordId") or virtual_record_id

            # From here on a record deleted while this run is in flight stops paying (paid_cache/orphan.py).
            orphan_guard = await self._begin_orphan_guard(record_id, record)

            # A connector being deleted owns its records, and the delete may yet be put back, so its
            # record events are held before anything is written: a stage redrive's states, a vector
            # rebuild (vectorDbOnly), the embeddings taken out below. This read decides only that:
            # the connector check further on reads the app again, since it can change meanwhile.
            # Known before the read below, as is whether this is a stage re-run: the finally block
            # keys on both if that read fails.
            resuming_enrichment = record_resuming_enrichment(record)
            # Before any hand-back below: a request the event carries is stored first, so a hand-back that is lost
            # still leaves it on the record; and a request the record holds makes this event a refresh.
            refresh_run = await self._settle_refresh_intent(event_type, payload, record, record_id, parse_now=parse_now)
            state = await self._refresh_state(refresh_run, record, payload) if refresh_run is not None else "open"
            if state == "unavailable" and paid_cache_access.writes_enabled():
                # Not a miss: the markers could not be read, and a refresh started on that could pay for the same calls twice. A
                # counted failure, so the broker retries it a bounded number of times (as a refresh whose purge lease cannot be taken).
                raise IndexingError(
                    f"The refresh completion marker of record {record_id} cannot be read", details={"record_id": record_id},
                )
            if refresh_run is not None and state == "done":
                platform_events.emit("record.refresh_intent.changed", change="deduped")
                # The refresh ran: a stored copy of its id (a clear that did not land) goes now, so the sweep does not send it
                # again and it does not age out as a request that was never served.
                await self._clear_intent(record_id, refresh_run.intent_id)
                if refresh_run.adopted:
                    # An independent update that adopted the request: its own work is still owed, so it goes on as a plain one.
                    for key in _INTENT_PAYLOAD_KEYS:
                        payload.pop(key, None)
                    refresh_run = RefreshRun(
                        seen=None, intent_id=None, refresh=False, id_at_start=refresh_run.id_at_start,
                    )
                else:
                    # A second event of a refresh that has run: nothing is left to do for it.
                    note(outcome="skipped", reason="refresh_already_ran")
                    refresh_run = None
                    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    return
            if (remaining := self._handback_remaining_s(record)) is not None:
                # A duplicate delivery during a provider's wait: the wait is kept and the delivery is handed back for the rest
                # of it, without an attempt. Clearing it here would let this event call the provider early.
                handed_back = True
                raise self._deferred_handback(record_id, payload, remaining)
            await self._clear_handed_back_wait(record_id, record)
            stages = payload.get("stages")
            stage_ingress = self.event_processor.stage_ingress
            stage_redrive = bool(
                event_type == EventTypes.REINDEX_RECORD.value
                and isinstance(stages, list) and stages and stage_ingress is not None
            )
            if event_type in _HELD_FOR_DELETE_EVENTS:
                if await work_held(_event_org(record, payload), record.get("connectorId"), models=True):
                    held_for_delete = True
                    if await self._set_aside(record_id, record, payload):
                        note(outcome="skipped", reason="on_hold", end_level=logging.DEBUG)
                        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        return
                    raise RecordOnHold(
                        f"record {record_id}: its organisation or connector is on hold",
                        delay_s=held_delay_s(), log_level=logging.DEBUG,
                    )
                deleting_id = gating_connector_id(record)
                if deleting_id and connector_state(await self._read_gating_app(deleting_id)) is ConnectorState.DELETING:
                    held_for_delete = True
                    raise RecordHeldForDelete(
                        f"connector {deleting_id} of record {record_id} is being deleted",
                        delay_s=HELD_FOR_DELETE_DELAY_S,
                    )

            if not parse_now and indexing_stopped(payload, record):
                # Before the stages and the connector's state: a stopped record runs neither, and keeps why it is stopped.
                refresh_run = await self._end_request_unserved(record_id, refresh_run)
                await self._skip_auto_index_off(record_id, record)
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            # An exact replay of a delivery that completed this record (a lost acknowledgement, a
            # rebalance) is answered by the replay set, an optimisation that is simply absent when Redis
            # is unreachable or evicted it. Decided before a stage redrive, which would run a completed
            # delivery's stages again; a lost hand-off still runs.
            replayed = bool(
                not already_indexed(event_type, payload, record)
                and replay_candidate(event_type, payload, record)
                and replayed_delivery(event_type, payload, record, await self._replay_entries(record_id, payload))
                and not (stage_ingress is not None and await stage_ingress.handoff_lost(record))
            )
            if replayed:
                # Acknowledged as an indexing event below, which owns the record's bookkeeping.
                stage_redrive = False

            if stage_redrive:
                stage_rev = payload.get("stageRev")
                # A null stageRev is a record selected before it had a revision.
                if "stageRev" in payload and (record.get("contentRev") or None) != (stage_rev or None):
                    # Selected on a revision the record has left: the new one runs its own
                    # stages, and a full reindex here would start a second pipeline beside it.
                    note(outcome="skipped", reason="stage_moved")
                    self.logger.debug(
                        f"Not re-running stages {stages} for record {record_id}: it moved from "
                        f"revision {stage_rev} to {record.get('contentRev')}"
                    )
                    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    return
                dispatched = await stage_ingress.redrive(
                    virtual_record_id,
                    record.get("contentRev"),
                    [str(s) for s in stages],
                    # A search asking for a record it found is not a request to redo work.
                    force=not payload.get("firstUse"),
                )
                if dispatched is not None:
                    # [] dispatched nothing: a newer release owns the revision, or every stage was current.
                    note(**({"reason": "stage_rerun"} if dispatched else {"outcome": "skipped", "reason": "nothing_to_rerun"}))
                    self.logger.debug(f"Re-running stages {stages} for record {record_id}: {dispatched}")
                    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    return
                if payload.get("firstUse"):
                    # A search is no reason to re-parse and re-embed a record; one the
                    # runtime never saw is left to an explicit reindex.
                    note(outcome="skipped", reason="no_stage_state")
                    self.logger.debug(
                        f"Not classifying record {record_id} on first use: no stage state for revision "
                        f"{record.get('contentRev')}"
                    )
                    for done in (IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE):
                        yield PipelineEvent(event=done, data=PipelineEventData(record_id=record_id))
                    return
                # The runtime never saw this revision: a full reindex dispatches every stage.
                stage_redrive = False

            doc = dict(record)

            # The guard stops a replayed newRecord from re-running the pipeline over
            # an indexed corpus. An explicit reindex (forceReindex) is the one case
            # that must run anyway, so it opts out rather than the guard being
            # relaxed for everyone: without this, reindex reports success while
            # doing nothing.
            # Indexed but with enrichment still IN_PROGRESS means the handler
            # that was enriching it was cut short: this delivery holds the
            # record (its lease, or this process's claim on it), so nothing
            # else is enriching it. Running it again
            # finishes the enrichment, which is what lets its queued duplicates
            # be promoted; acknowledging it here would leave them parked.
            # Decided before anything is taken out of the vector store: an event that is
            # acknowledged here must leave the record's points exactly as they are.
            resuming_enrichment = record_resuming_enrichment(doc)
            if (remaining := self._handback_remaining_s(doc)) is not None:
                handed_back = True
                raise self._deferred_handback(record_id, payload, remaining)
            await self._clear_handed_back_wait(record_id, doc)
            idle = already_indexed(event_type, payload, doc)
            if replayed or (idle and not (stage_ingress is not None and await stage_ingress.handoff_lost(doc))):
                # The finally block releases queued copies from here, and that is a write, so a
                # delete marked since the check above is seen first: the connector's app is read
                # again, as at the connector check below.
                deleting_id = gating_connector_id(record)
                if deleting_id and connector_state(await self._read_gating_app(deleting_id)) is ConnectorState.DELETING:
                    held_for_delete = True
                    raise RecordHeldForDelete(
                        f"connector {deleting_id} of record {record_id} is being deleted",
                        delay_s=HELD_FOR_DELETE_DELAY_S,
                    )
                note(outcome="skipped", reason="replayed" if replayed else "already_indexed")
                if replayed:
                    platform_events.emit("indexing.replay.acknowledged", service="indexing")
                    self.logger.debug(f"Replay of a delivery that already completed record {record_id}: acknowledged")
                else:
                    self.logger.debug(f"Indexing already done for record {record_id} with virtual_record_id {virtual_record_id}")
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return
            # Read before the download, so the COMPLETED write never names a revision newer than the bytes it indexed.
            begin_run_revision({**record, "_key": record_id})
            run_copy.begin(record_id, record)
            run_started_ms = get_epoch_timestamp_in_ms()
            seen = record.get("lastIndexTimestamp")
            run_seen_done = seen if isinstance(seen, int) and not isinstance(seen, bool) else None

            if event_type in (
                EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value, EventTypes.REINDEX_RECORD.value
            ) and not payload.get("vectorDbOnly") and payload.get(replay_set.EVENT_ID_KEY):
                # The sink remembers this delivery when it writes COMPLETED, as a call of its own.
                replay_set.begin_delivery(self._replay_ref(payload))

            vector_db_only = bool(payload.get("vectorDbOnly"))
            # Nothing is taken out of the vector store ahead of the work. The record still holds its
            # vrid, so a delete here only rewrote the points' membership and left what search serves as
            # it was; the points a re-parse replaces go with the old vrid once the record has moved to
            # its new one (the abandoned-vrid path in EventProcessor.on_event, which replaces the record's
            # vrid before the parse).

            # Check if record is from a connector and if the connector is active.
            # UPDATE_RECORD is included: without it an update for a disabled
            # connector runs the full pipeline, fails once the connector has been
            # removed from connectors_map, and burns every delivery attempt (each
            # holding a Pool.INDEX slot) before landing on FAILED instead of
            # AUTO_INDEX_OFF. vectorDbOnly still opts out — the vector-store
            # rebuild deliberately re-embeds disabled connectors from blob.
            # The consumers settle some of these events at read time with the
            # same rule (connector_off_events.read_time_outcome); a change to
            # the steps here belongs there too.
            if connector_gated_event(event_type, payload):
                connector_id = gating_connector_id(record)
                if connector_id:
                    connector_instance = await self.event_processor.graph_provider.get_document(
                        connector_id,
                        CollectionNames.APPS.value,
                        # Same reason as the record read above: the two yields
                        # below ack the message and leave the record QUEUED, so
                        # an unreadable graph must not reach them by looking
                        # like a deleted connector.
                        raise_on_error=True,
                    )
                    state = connector_state(connector_instance)
                    source_name = (connector_instance or {}).get("name") or None
                    if state is ConnectorState.DELETING:
                        # Before anything is written: the delete may yet be put back, so the event is
                        # held rather than dropped, a forced re-index included. Also reached when the
                        # delete began while the embeddings were being deleted above.
                        held_for_delete = True
                        raise RecordHeldForDelete(
                            f"connector {connector_id} of record {record_id} is being deleted",
                            delay_s=HELD_FOR_DELETE_DELAY_S,
                        )
                    if resuming_enrichment and state is not ConnectorState.ACTIVE:
                        # Stays searchable: only the enrichment is given up. Its
                        # end lets the finally block promote the QUEUED copies.
                        await self._end_enrichment_without_running(
                            record_id,
                            ENRICHMENT_STOPPED_CONNECTOR_OFF
                            if state is ConnectorState.OFF
                            else ENRICHMENT_STOPPED_CONNECTOR_REMOVED,
                        )
                        refresh_run = await self._end_request_unserved(record_id, refresh_run)
                        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        return
                    if state is ConnectorState.REMOVED:
                        if parse_now:
                            # As for a turned-off connector below: no run will write the marker the reader waits for.
                            await self._mark_parse_now(record_id, record, ParseNowStatus.FAILED, reason=CONNECTOR_REMOVED)
                        refresh_run = await self._end_request_unserved(record_id, refresh_run)
                        note(outcome="skipped", reason="connector_missing")
                        self.logger.debug(
                            f"Skipping indexing for record {record_id}: "
                            f"connector instance {connector_id} not found (possibly deleted)."
                        )
                        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        return
                    if state is ConnectorState.OFF:
                        self.logger.debug(
                            f"Skipping indexing for record {record_id}: "
                            f"connector instance {connector_id} is inactive."
                        )
                        if parse_now:
                            # The reader is waiting on the marker, which no run will ever write.
                            await self._mark_parse_now(record_id, record, ParseNowStatus.FAILED, reason=CONNECTOR_OFF)
                        # Update status to MANUAL_INDEXING and reson to connector is inactive
                        if not indexing_stopped(payload, record):  # that reason stays: turning the connector on would index it
                            await self.__update_document_status(
                                record_id=record_id,
                                indexing_status=ProgressStatus.AUTO_INDEX_OFF.value,
                                extraction_status=record.get("extractionStatus", ProgressStatus.NOT_STARTED.value),
                                reason=CONNECTOR_OFF,
                            )
                        refresh_run = await self._end_request_unserved(record_id, refresh_run)
                        note(outcome="skipped", reason="connector_inactive")
                        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        return



            # A Force reindex the event is, or the record holds, was asked for and runs. A fields-only record costs
            # nothing: it is marked done below.
            asked_for = refresh_run is not None and (refresh_run.refresh or refresh_run.seen or refresh_run.intent_id)
            if (
                not parse_now and not asked_for and not is_fields_only(record)
                and auto_indexing_turned_off(
                    event_type, payload, record, held_for_manual=await self._parked_while_off_on_manual(record, payload),
                )
            ):
                await self._skip_auto_index_off(record_id, record)
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            if parse_now:
                refusal = await self._parse_now_refusal(record, payload)
                if refusal is not None:
                    reason, redundant = refusal
                    (self.logger.debug if redundant else self.logger.warning)(
                        "Not parsing record %s now: %s", record_id, reason
                    )
                    # Final: a reader that sent this must not wait for a marker. An event from another
                    # org or from a user without access is not one a reader sent: it writes nothing.
                    if (
                        not redundant
                        and _event_org(record, payload)
                        and payload.get("requestedByUserId")
                        and reason != _PARSE_NOW_NO_ACCESS
                    ):
                        await self._mark_parse_now(record_id, record, ParseNowStatus.FAILED, reason=reason)
                    note(outcome="skipped", reason="parse_now_refused")
                    record = None
                    parse_now_refused = True
                    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    return
                # Automatic indexing off: the content is stored and the record left exactly as it is.
                store_only = record.get("indexingStatus") in _STORE_ONLY_STATUSES
                # The event names the record and little else.
                for field in ("recordName", "origin", "version", "filePath"):
                    if payload.get(field) is None and record.get(field) is not None:
                        payload[field] = record[field]
                begin_run(ParseNowRun(store_only=store_only, content_rev=record.get("contentRev")))
                # A marker left by an earlier attempt must not read as this one's outcome.
                await self._mark_parse_now(record_id, record, ParseNowStatus.IN_PROGRESS)

            # A pushed item that came without content has nothing to fetch: it ends as its push left it, and whatever an
            # earlier text left behind goes. Content that arrives meanwhile has its own event. Below the parse-now
            # refusal, so a refused event writes nothing here either. A release or iteration without content keeps the
            # end any connector's has, further down.
            if (
                follows_its_content(record.get("connectorName")) and not record.get("storageDocumentId")
                and not is_fields_only(record)
            ):
                await self._deindex_record(record_id, payload)
                if parse_now:
                    await self._mark_parse_now_empty(record_id)
                refresh_run = await self._end_request_unserved(record_id, refresh_run)
                # Copies of the same bytes that waited for this record get their own turn.
                await self._trigger_next_queued_duplicate(
                    record_id, record.get("virtualRecordId"), run_md5=record.get("md5Checksum"),
                    fail_copies_on_error=messaging_env.stranded_record_republish_after_seconds <= 0,
                )
                note(outcome="skipped", reason="no_content")
                in_trash = True
                record = None
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            # Parse-now, recovery and republish build their event from the RECORDS document, which has no extension:
            # a file's is on its FILES document. Read before anything is purged and before the budget and the gate use
            # it. An outage raises (retried) rather than reading as "no extension", which would refuse or misjudge it.
            if extension in (None, "", "unknown") and record.get("recordType") == RecordTypes.FILE.value:
                file_doc = await self.event_processor.graph_provider.get_document(
                    record_id, CollectionNames.FILES.value, raise_on_error=True
                )
                if file_doc and file_doc.get("extension"):
                    extension = payload["extension"] = file_doc["extension"]

            # After the parse-now refusal above, which writes nothing: a refused event never purges.
            if paid_cache_run.refresh_requested(payload):
                # An explicit request to pay for every model output again: the record's stored set goes
                # first, and the run bypasses lookups. A storage failure raises and the event is retried.
                refresh_org = payload.get("orgId") or record.get("orgId")
                if refresh_org:
                    paid_cache = paid_cache_access.paid_cache_for(self.config_service, self.logger)
                    # The identity of the refresh across broker requeues: the delivery id a consumer keeps through its
                    # own re-queues (a republish gets a new envelope event id, so that one names only one delivery).
                    event_id = (
                        payload.get(refresh_intent.PAYLOAD_ID_KEY)
                        or payload.get(replay_set.DELIVERY_ID_KEY) or payload.get(replay_set.EVENT_ID_KEY)
                    )
                    try:
                        async with paid_cache.refresh_purge(refresh_org, record_id, str(event_id or uuid.uuid4().hex)) as must_purge:
                            if must_purge:
                                # A failure raises out of the block: no marker is written, and the redelivery purges.
                                # Only what existed before this purge started goes, by the object store's own clock
                                # (never this process's): a DELETE that lands after this delivery lost its lease leaves
                                # what the delivery that took over has stored since.
                                await paid_cache.purge_for_refresh(refresh_org, record_id)
                    except RefreshPurgeInProgress as exc:
                        # Nothing has been written for this delivery: the bookkeeping below skips it, as for a
                        # record held for its connector's delete (no FAILED, no queued duplicate, no status rewrite).
                        held_for_refresh = True
                        # Queue time, not a failure: handed back after a delay without counting an attempt.
                        raise RefreshPurgeHeld(str(exc), delay_s=REFRESH_HANDBACK_DELAY_S) from exc
                    # A redelivery of the same event (must_purge False) still refreshes: it reuses only what its first
                    # delivery stored, as that delivery's manifest lists it, and pays for the rest. The event id names
                    # the refresh for the parsing service too.
                    paid_cache_run.begin_run(
                        refresh_org, record_id, None, "index", refresh=True, reuse_prior_attempt=not must_purge,
                        refresh_token=str(event_id) if event_id else None,
                    )

            if follows_its_content(record.get("connectorName")):
                # An event can come after a later push of the same item: the text read is the stored one, and so is its type.
                mime_type = payload["mimeType"] = record.get("mimeType") or mime_type
                payload["recordName"] = record.get("recordName") or payload.get("recordName")
            # Fallback: Get mimeType from database record if payload has empty/unknown value
            if mime_type == "unknown" or not mime_type:
                # The dispatch reads the payload's mime: it must be the one judged here.
                mime_type = payload["mimeType"] = record.get("mimeType") or "unknown"
            # A pushed record's title is the client's text, and a reader takes an ending from the name where the record
            # has none (an inline text "a.rtf" would be opened by LibreOffice). Its stored type says what it is.
            if record.get("connectorName") == Connectors.CUSTOM_SOURCE.value:
                kind = file_types.by_mime(mime_type)
                if kind is not None and kind.extensions:
                    ending = kind.extensions[0]
                    if kind.route is Route.CODE:
                        # One source type covers dialects (TypeScript and TSX, C and its headers): within it the
                        # ending of the title, else the one the event names, picks the dialect.
                        title = payload.get("recordName") or record.get("recordName") or ""
                        endings = (title.rpartition(".")[2].lower() if "." in title else "", extension)
                        ending = next((e for e in endings if e in kind.extensions), ending)
                    extension = payload["extension"] = ending
            # The consumer sized the budget from the event's labels; the parsing client sizes it from these.
            record_budget.resize_to(extension, mime_type)

            # CODE_FILE records always carry text/plain as their mime type, so the
            # mime-based extension fallback below would resolve to "txt" for every
            # code file. Derive the extension from the file name instead, which is
            # always present as recordName (e.g. "main.py", "index.ts").
            code_file_extension = None
            if doc.get("recordType") == RecordTypes.CODE_FILE.value:
                record_name = payload.get("recordName") or record.get("recordName")
                if record_name and "." in record_name:
                    code_file_extension = record_name.rsplit(".", 1)[-1].lower()

            self.logger.debug("mime_type: %s, extension: %s", mime_type, extension)

            # Folder / tree-node records are skeleton graph entries with no
            # streamable content (created by tree-aware connectors like
            # GitLab repo sync, Azure Blob, Google Drive, Dropbox). They
            # legitimately enter Kafka as NEW_RECORD / REINDEX_RECORD
            # events because the connector still needs them in the graph
            # for parent/child traversal, but they must NOT be indexed —
            # downstream streaming would either 404 or no-op. Mark them
            # COMPLETED (same pattern as the "already indexed" short-
            # circuit above) so subsequent reindex events are no-ops.
            note(**logged_file_type(extension, mime_type))
            is_folder_mime = mime_type in FOLDER_MIME_TYPES
            is_folder_record = record.get("isFile") is False
            if is_folder_mime or is_folder_record:
                self.logger.debug(
                    f"Skipping indexing for folder record {record_id} "
                    f"(mime_type={mime_type}, isFile={record.get('isFile')})"
                )
                await self.__update_document_status(
                    record_id=record_id,
                    indexing_status=ProgressStatus.COMPLETED.value,
                    extraction_status=ProgressStatus.COMPLETED.value,
                    reason=FOLDER_NOTHING_TO_INDEX,
                )
                note(outcome="skipped", reason="folder")
                yield PipelineEvent(
                    event=IndexingEvent.PARSING_COMPLETE,
                    data=PipelineEventData(record_id=record_id),
                )
                yield PipelineEvent(
                    event=IndexingEvent.INDEXING_COMPLETE,
                    data=PipelineEventData(record_id=record_id),
                )
                return
            if is_fields_only(record):
                # Marked done as a folder is, so a reindex of one is a no-op too.
                self.logger.debug(f"Skipping indexing for {record.get('recordType')} record {record_id}: fields only")
                await self.__update_document_status(
                    record_id=record_id,
                    indexing_status=ProgressStatus.COMPLETED.value,
                    extraction_status=ProgressStatus.COMPLETED.value,
                    reason=FIELDS_ONLY_NOTHING_TO_INDEX,
                )
                note(outcome="skipped", reason="fields_only")
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            if vector_db_only and event_type == EventTypes.REINDEX_RECORD.value:
                async for event in self._index_from_blob(
                    record_id=record_id,
                    record=record,
                    payload=payload,
                    virtual_record_id=virtual_record_id,
                    event_type=event_type,
                ):
                    yield event
                return

            is_code_file = is_judged_by_name(doc)

            # A CODE_FILE's mime is not trustworthy: connectors that walk a git tree default it
            # to text/plain for anything they don't recognise, which would let archives and media
            # through as text. It is judged on the filename extension alone.
            known_size = doc.get("sizeInBytes")
            decision = file_types.gate_decision(
                mime=mime_type,
                extension=extension,
                record_name=payload.get("recordName"),
                is_code_file=is_code_file,
                code_file_extension=code_file_extension,
                file_path=payload.get("filePath"),
                size_bytes=known_size,
                disabled=await self._disabled_file_types(),
            )

            if not decision.supported:
                self.logger.debug(f"Unsupported file: mime type {mime_type}, extension {decision.judged_extension}")
                reason = (
                    file_too_large_to_read(decision.limited_as)
                    if decision.refusal == "too_large"
                    else unsupported_file_type(decision.judged_extension, envelope=decision.envelope)
                )
                await self.__update_document_status(
                    record_id=record_id,
                    indexing_status=ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
                    extraction_status=ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
                    reason=reason,
                )
                note(
                    outcome="skipped", reason="too_large" if decision.refusal == "too_large" else "unsupported_type",
                    **logged_file_type(decision.judged_extension, mime_type),
                )

                # Yield both events for unsupported file types
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            # The source paused the whole connector: a record it would stream is put back in line
            # before it takes a download place. A reader waiting on it (parse now, enrichment) still asks.
            connector_id = record.get("connectorId")
            paused_s = (
                None if resuming_enrichment or parse_now or not connector_id or (payload and payload.get("signedUrl"))
                else self._connector_pauses.hold(connector_id, get_epoch_timestamp_in_ms())
            )
            if paused_s is not None and await self._defer_for_rate_limit(
                paused_s, record_id=record_id, record=record, source=source_name, quiet=True,
            ) is not None:
                self._connector_pauses.count_held(connector_id)
                record = None
                yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                return

            # Always: the consumer holds a record that would sit on its file
            # waiting for a parse slot back until it is not downloaded yet.
            yield PipelineEvent(
                event=IndexingEvent.START_DOWNLOAD,
                data=PipelineEventData(
                    record_id=record_id,
                    size_bytes=known_size if isinstance(known_size, int) and known_size > 0 else None,
                    # The reader the gate's judgement selects: the code-file dispatch, else the type that decides how
                    # the file is read (None when neither names one: the consumer then reads it from the labels).
                    reader=(
                        decision.route.route.value if decision.route is not None
                        else decision.file_type.route.value if decision.file_type is not None and decision.file_type.route is not None
                        else None
                    ),
                ),
            )

            # A .log/.cfg whose size the record does not say is held to the hard limit as it
            # downloads, whatever reads it (the gate refused the ones that say it).
            download_limit = (
                file_types.TEXT_LOG_HARD_LIMIT_BYTES if decision.limited_as is not None else None
            )

            # The same payload object on either download path; the gate's reader goes with it.
            event_data_for_processor = {"eventType": event_type, "payload": payload, "gateRoute": decision.route}

            # Try signed URL first if available, fallback to connector streaming if it fails
            signed_url_success = False

            if payload and payload.get("signedUrl"):
                self.logger.debug(f"Signed URL received for record {record_id}")
                try:
                    with stage("download"):
                        response = await self._download_from_signed_url(
                            signed_url=payload["signedUrl"], record_id=record_id, doc=doc,
                            max_bytes=download_limit,
                        )
                    if not response:
                        raise Exception("Failed to download file from signed URL")
                except (RequeueWithoutAttempt, SpoolBodyTooLarge):
                    # The spool is full (queue time) or the body outgrew its whole budget: the connector stream
                    # would need the same room, or meet the same size.
                    raise
                except ResponseTooLargeError:
                    # Refused for its size: the connector stream would only fetch the same bytes.
                    await self._refuse_too_large(record_id, decision.limited_as)
                    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                    return
                except Exception as e:
                    # Degraded, not failed: the connector stream is tried next. No text: it can carry the URL.
                    log_failure(
                        self.logger, "index.download_fallback", e, level=logging.WARNING, include_error_text=False,
                    )
                else:
                    if isinstance(response, SpoolHandle):
                        # The file stays on disk: the parse is given the handle, next to (not inside) the payload, which is
                        # serialised and republished. A parser that cannot read a file reads it into bytes itself.
                        spool_handle = response
                        response = None
                        note(size_bytes=spool_handle.size)
                    else:
                        payload["buffer"] = response
                        note(size_bytes=len(response))
                    on_event_gen = self._start_event(event_data_for_processor, spool_handle)
                    try:
                        async for event in on_event_gen:
                            if event.event == IndexingEvent.PARSING_COMPLETE:
                                # Parsed: the file's bytes must not outlive the
                                # parse through embedding, storage and upsert.
                                payload.pop("buffer", None)
                                response = None
                            yield event
                    finally:
                        await on_event_gen.aclose()
                        payload.pop("buffer", None)
                        response = None

                    signed_url_success = True
                    return

            if not signed_url_success:
                self.logger.debug(f"No signed URL received for record {record_id}")
                try:
                    jwt_payload  = {
                        "orgId": payload["orgId"],
                        "scopes": [TokenScopes.CONNECTOR_SIGNED_URL.value],
                    }
                    token = await generate_jwt(self.config_service, jwt_payload)
                    self.logger.debug(f"Generated JWT token for message {message_id}")

                    endpoints = await self.config_service.get_config(config_node_constants.ENDPOINTS.value)
                    connector_url = endpoints.get("connectors").get("endpoint", DefaultEndpoints.CONNECTOR_ENDPOINT.value)

                    too_large: str | None = None
                    # A connector may pad a slow answer to keep it alive; a waiting reader keeps the short limit.
                    padding = "" if resuming_enrichment or parse_now else "?allowPadding=true"
                    try:
                        with stage("download"):
                            response = await make_api_call(
                                route=f"{connector_url}/api/v1/internal/stream/record/{record_id}{padding}", token=token,
                                max_bytes=download_limit, spool_body=True,
                                size_hint=known_size if isinstance(known_size, int) and known_size > 0 else None,
                                # A repository's file is indexed as its own lines: never as the JSON it parses to.
                                raw_body=is_repository_connector(payload.get("connectorName") or (record or {}).get("connectorName")),
                            )
                    except SpoolFull as full:
                        raise SpoolFullRequeue(
                            f"{record_id}: the indexing spool has no room", delay_s=REQUEUE_DELAY_S,
                        ) from full
                    except ApiCallTimedOut as stalled:
                        if resuming_enrichment or parse_now:
                            raise  # a reader is waiting: the ordinary retry, not a wait of minutes
                        raise DownloadStalledRequeue(f"{record_id}: the download from the connector stalled") from stalled
                    except ResponseTooLargeError:
                        await self._refuse_too_large(record_id, decision.limited_as)
                        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        return
                    except Exception as fetch_exc:
                        if isinstance(fetch_exc, ApiCallError) and fetch_exc.status_code == HttpStatusCode.PAYLOAD_TOO_LARGE.value:
                            # The connector refused the file for its size, which it could not know at sync: the record
                            # ends as it would have then (content indexing off, with the connector's reason), not failed.
                            # Here, not in its own clause: every other error must still reach the rate-limit deferral.
                            too_large = fetch_exc.source_reason or SOURCE_FILE_TOO_LARGE
                        # A reader is waiting: a deferral of hours is the ordinary retry's job to refuse.
                        elif resuming_enrichment or parse_now or not await self._defer_rate_limited_record(
                            fetch_exc, record_id=record_id, record=record, source=source_name
                        ):
                            raise
                        response = None
                    if too_large is not None:
                        # Out of the except: a write that fails here raises with no 413 as its context, which the
                        # classifier would read as terminal; a lost write is retried.
                        if resuming_enrichment:
                            # Indexed already: only the enrichment ends, so the record stays searchable and the
                            # finally block releases its queued copies (it releases none from AUTO_INDEX_OFF).
                            await self._end_enrichment_without_running(record_id, too_large)
                        elif await self.__update_document_status(
                            record_id=record_id,
                            indexing_status=ProgressStatus.AUTO_INDEX_OFF.value,
                            extraction_status=record.get("extractionStatus") or ProgressStatus.NOT_STARTED.value,
                            reason=too_large,
                        ) is None:
                            # Not stored: completing the delivery would leave the record waiting with no reason.
                            raise IndexingError(
                                f"Could not store the size refusal of record {record_id}", details={"record_id": record_id},
                            )
                        if parse_now:
                            # AUTO_INDEX_OFF says nothing to the marker: the waiting reader is told this file's content
                            # cannot be had, as for a type that cannot be read (a permanent outcome, not a retry)
                            await self._mark_parse_now(
                                record_id, record, ParseNowStatus.FILE_TYPE_NOT_SUPPORTED, reason=too_large,
                            )
                        note(outcome="skipped", reason="too_large")
                        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        return
                    if response is not None and isinstance(response.get("data"), SpoolHandle):
                        # Owned before the next await, so the finally releases it whatever happens from here.
                        spool_handle = response["data"]
                    if response is None:
                        # Handled: the record waits for the stranded sweep, or
                        # was failed for good. Neither leaves copies to release.
                        record = None
                        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id=record_id))
                        return
                    if is_deferred(record):
                        await self._end_rate_limit_wait(record_id)

                    if spool_handle is not None and response["data"] is spool_handle:
                        # As on the signed-URL path: the handle goes to the parse, never into the payload.
                        response["data"] = None
                        note(size_bytes=spool_handle.size)
                    else:
                        event_data_for_processor["payload"]["buffer"] = response["data"]
                        if isinstance(response["data"], (bytes, bytearray)):
                            note(size_bytes=len(response["data"]))

                    # Yield events from the event processor.
                    # Explicitly aclose() the generator so its frame (which holds the large
                    # file bytes) is released immediately — not deferred to async-GC.
                    on_event_gen = self._start_event(event_data_for_processor, spool_handle)
                    try:
                        async for event in on_event_gen:
                            if event.event == IndexingEvent.PARSING_COMPLETE:
                                # Parsed: the file's bytes must not outlive the
                                # parse through embedding, storage and upsert.
                                payload.pop("buffer", None)
                                response = None
                            yield event
                    finally:
                        await on_event_gen.aclose()
                        payload.pop("buffer", None)
                        # Drop the local reference too: process_event is itself an
                        # async generator, so its frame outlives this block until
                        # the caller closes it.
                        response = None

                    return
                except SameBytesSkipPending:
                    raise  # a hand-back, not a failure: the outer handler leaves the record alone
                except RequeueWithoutAttempt:
                    raise  # queue time: the consumer hands the message back only for the exception itself
                except IndexingError:
                    error_occurred = True
                    raise  # preserve DocumentProcessingError and other IndexingError subtypes
                except Exception as e:
                    error_occurred = True
                    error_msg = str(e)
                    raise Exception(error_msg) from e  # unknown errors only
        except GeneratorExit:
            # The consumer closes this generator (via aclose()) when a
            # timeout/shutdown cancels the task that was iterating it —
            # e.g. while parked waiting for the parsing semaphore. That
            # cancellation is delivered to the consumer's loop, not here, so
            # without this handler error_occurred would stay False and the
            # record would be left IN_PROGRESS forever. is_final_failure
            # (set by the consumer before we started) still governs whether
            # this becomes a terminal FAILED or a QUEUED retry below.
            error_occurred = True
            cancelled = True
            error_msg = "Record processing was cancelled (handler closed)"
            raise
        except asyncio.CancelledError as ce:
            error_occurred = True
            cancelled = True
            error_msg = "Record processing was cancelled"
            last_exception = ce
            raise
        except PrecisionFlip as flip:
            # The embedding server serves other weights than this index holds: the message goes back
            # with no attempt counted, and the record is never failed for it.
            error_occurred = True
            precision_flipped = True
            error_msg = str(flip)
            last_exception = flip
            self.logger.debug(f"Record {record_id} handed back: {error_text(flip)}")
            raise
        except IndexingError as ie:
            flip = precision_flip_in(ie)
            if flip is not None:
                error_occurred = True
                precision_flipped = True
                error_msg = str(flip)
                last_exception = flip
                self.logger.debug(f"Record {record_id} handed back: {flip}")
                raise flip from ie
            queued = admission_wait_in(ie)
            if queued is not None:
                # A parse slot that did not come free, wrapped by a reader as a failure: queue time, not a bad file.
                error_occurred = True
                handed_back = True
                error_msg = str(queued)
                last_exception = queued
                raise queued from ie
            error_occurred = True
            error_msg = str(ie)
            last_exception = ie
            last_exception = self._orphan_outcome(ie, orphan_guard, record_id) or last_exception
            if last_exception is not ie:
                handed_back = isinstance(last_exception, RecordHandBack)
                raise last_exception from ie
            if (wait := provider_rate_limit_wait(ie)) is not None:
                # One draw of the jitter, used for the limit check and the stored deadline alike.
                delay = handback_delay_s(wait, self._rate_limited_since_ms(record), self._handback_clock_ms(record))
                too_long = self._rate_limited_too_long(record_id, record, delay, budget=is_budget_refusal(ie))
                if too_long is not None:
                    last_exception, error_msg = too_long, str(too_long)
                    raise too_long from ie
                # The hand-back is bounded by the time of its first hand-back, stored here (the broker's own budget is not used),
                # so it is only made when that was stored: otherwise this stays an ordinary failure, counted by its attempts.
                if await self._hand_back_for_provider_wait(record_id, record, delay):
                    handed_back = True
                    raise ProviderRateLimitRequeue(f"{record_id}: {ie}", delay_s=delay) from ie
            elif dependency_outage(ie) is not None:
                try:
                    outage = await self._wait_out_dependency(ie, record_id, record, payload)
                except asyncio.CancelledError:
                    cancelled = True  # a cancel inside the outage bookkeeping is not a verdict on the record
                    raise
                assert outage is not None
                # A service the record needs refused before doing any work for it: not the record's doing, so it waits.
                handed_back = isinstance(outage, DependencyUnavailableRequeue)
                last_exception, error_msg = outage, str(outage)
                raise outage from ie
            elif (refusal := provider_refusal_wait(ie)) is not None:
                # The provider refused before anything was sent (open circuit): not this record's doing, so it waits instead of
                # failing on its attempts. Bounded by wall time when the record can store its first wait, else by the backstop.
                delay = handback_delay_s(refusal, self._rate_limited_since_ms(record), self._handback_clock_ms(record))
                too_long = self._rate_limited_too_long(record_id, record, delay, refused=True)
                if too_long is not None:
                    last_exception, error_msg = too_long, str(too_long)
                    raise too_long from ie
                if await self._hand_back_for_provider_wait(record_id, record, delay):
                    handed_back = True
                    raise ProviderRateLimitRequeue(f"{record_id}: {ie}", delay_s=delay) from ie
                handed_back = True
                raise ProviderRefusalRequeue(f"{record_id}: {ie}", delay_s=delay, log_level=logging.INFO) from ie
            if isinstance(ie, RequeueWithoutAttempt):
                # Queue time, not a verdict on the record (a sibling of its virtual record holds the lease on it): it goes back in
                # line, QUEUED, even on its last counted delivery; the consumer hands the message back and refunds the attempt.
                handed_back = True
            raise  # preserve DocumentProcessingError and other IndexingError subtypes
        except (SameBytesSkipPending, RecordSavedMeanwhile):
            skip_pending = True
            raise
        except RecordHeldForDelete as hold:
            # Not a failure: the consumer hands the message back, and nothing is written for it.
            self.logger.debug(f"Record {record_id} held: {hold}")
            raise
        except RefreshPurgeHeld:
            self.logger.debug(f"Record {record_id} held: another delivery of its refresh is purging")
            raise
        except Exception as e:
            flip = precision_flip_in(e)
            if flip is not None:
                error_occurred = True
                precision_flipped = True
                error_msg = str(flip)
                last_exception = flip
                self.logger.debug(f"Record {record_id} handed back: {flip}")
                raise flip from e
            queued = admission_wait_in(e)
            if queued is not None and queued is not e:
                # A parse slot that did not come free, wrapped by a reader as a failure: queue time, not a bad file.
                error_occurred = True
                handed_back = True
                error_msg = str(queued)
                last_exception = queued
                raise queued from e
            error_occurred = True
            error_msg = str(e)
            last_exception = e
            last_exception = self._orphan_outcome(e, orphan_guard, record_id) or last_exception
            if last_exception is not e:
                handed_back = isinstance(last_exception, RecordHandBack)
                raise last_exception from e
            if (wait := provider_rate_limit_wait(e)) is not None:
                # The provider said when it can serve again: come back then, with no attempt spent on the wait, until the
                # time the record has spent rate-limited passes the limit.
                # One draw of the jitter, used for the limit check and the stored deadline alike.
                delay = handback_delay_s(wait, self._rate_limited_since_ms(record), self._handback_clock_ms(record))
                too_long = self._rate_limited_too_long(record_id, record, delay, budget=is_budget_refusal(e))
                if too_long is not None:
                    last_exception, error_msg = too_long, str(too_long)
                    raise too_long from e
                # The hand-back is bounded by the time of its first hand-back, stored here (the broker's own budget is not used),
                # so it is only made when that was stored: otherwise this stays an ordinary failure, counted by its attempts.
                if await self._hand_back_for_provider_wait(record_id, record, delay):
                    handed_back = True
                    raise ProviderRateLimitRequeue(f"{record_id}: {e}", delay_s=delay) from e
            elif dependency_outage(e) is not None:
                try:
                    outage = await self._wait_out_dependency(e, record_id, record, payload)
                except asyncio.CancelledError:
                    cancelled = True  # a cancel inside the outage bookkeeping is not a verdict on the record
                    raise
                assert outage is not None
                # A service the record needs refused before doing any work for it: not the record's doing, so it waits.
                handed_back = isinstance(outage, DependencyUnavailableRequeue)
                last_exception, error_msg = outage, str(outage)
                raise outage from e
            elif (refusal := provider_refusal_wait(e)) is not None:
                # The provider refused before anything was sent (open circuit): not this record's doing, so it waits instead of
                # failing on its attempts. Bounded by wall time when the record can store its first wait, else by the backstop.
                delay = handback_delay_s(refusal, self._rate_limited_since_ms(record), self._handback_clock_ms(record))
                too_long = self._rate_limited_too_long(record_id, record, delay, refused=True)
                if too_long is not None:
                    last_exception, error_msg = too_long, str(too_long)
                    raise too_long from e
                if await self._hand_back_for_provider_wait(record_id, record, delay):
                    handed_back = True
                    raise ProviderRateLimitRequeue(f"{record_id}: {e}", delay_s=delay) from e
                handed_back = True
                raise ProviderRefusalRequeue(f"{record_id}: {e}", delay_s=delay, log_level=logging.INFO) from e
            if isinstance(e, RequeueWithoutAttempt):
                # Queue time (a parse that waited out its slot), as in the IndexingError arm: back in line, QUEUED,
                # even on its last counted delivery.
                handed_back = True
            # Not logged: the consumer's index.end writes the failure once.
            raise  # bare re-raise — preserves IndexingError / DocumentProcessingError
        finally:
            # First, and synchronous: a cancel or GeneratorExit during the awaits below cannot skip it.
            if spool_handle is not None:
                spool_handle.release()
                spool_handle = None
            if orphan_guard is not None:
                orphan_guard.finish()
            if stage_redrive or held_for_delete or held_for_refresh or skip_pending or event_type == EventTypes.DELETE_RECORD.value:
                # A stage re-run owns none of the record's bookkeeping (statuses, queued
                # duplicates, index notifications); its stage state records the outcome.
                # A held event has done nothing yet, and its record is the delete's.
                # A delete indexes nothing, so it has no status to settle, and a failed one is
                # redelivered: its id may name a live record by now (purged, then pushed again).
                pass
            elif error_occurred and record_id:
                if parse_now and current_run() is None:
                    # Failed before the run began: its writes are still shaped, so a store-only
                    # record keeps its own status. A record that cannot be read is treated as one.
                    try:
                        early = await self.event_processor.graph_provider.get_document(
                            record_id, CollectionNames.RECORDS.value
                        )
                    except Exception:
                        early = None
                    store_only = early is None or early.get("indexingStatus") in _STORE_ONLY_STATUSES
                    begin_run(ParseNowRun(store_only=store_only, content_rev=(early or {}).get("contentRev")))
                # Only update DB status to FAILED if this is the final failure
                # (terminal error or dead-letter after max retries)
                is_final = payload.get("is_final_failure")

                # Terminal errors are always final, even on the first attempt.
                # is_final_failure is set before the handler runs (based on retry count),
                # so it is False on attempt 1 — but the consumer classifies terminal errors
                # only after the handler raises. Check the exception here instead.
                if last_exception is not None and (
                    MessageErrorClassifier.classify_by_exception(last_exception)
                    == MessageErrorType.TERMINAL
                ):
                    is_final = True

                if precision_flipped:
                    # A flip is never final: the record waits in the broker for the setting to be put right.
                    is_final = False

                if is_final is None:
                    self.logger.warning(
                        f"Missing is_final_failure flag for record {record_id}, "
                        f"defaulting to True (safe fail-fast). This may indicate a bug in the consumer."
                    )
                    is_final = True

                if handed_back:
                    # A provider's rate limit is not a verdict on the record, even on its last attempt: it goes back in line
                    # like a transient failure (QUEUED, no processing start), so the broker's delay is the only wake-up and
                    # the stale-record scan does not mistake the wait for a crash and call the provider again.
                    is_final = False

                if cancelled:
                    # Checked before is_final: a cancellation is not a verdict
                    # on the record. The broker entry was never acknowledged
                    # (Redis) or committed (Kafka), so it comes back regardless
                    # of how many attempts it had used. Writing FAILED here --
                    # which the is_final branch would do, clearing
                    # processingStartedAt with it -- would both misreport the
                    # record and drop the one marker the stale-record scan
                    # needs to recover it if this process never returns.
                    self.logger.debug(
                        f"Record {record_id} cancelled mid-flight; leaving it "
                        f"IN_PROGRESS for redelivery or stale recovery"
                    )
                elif is_record_deleted(last_exception):
                    # Nothing to mark FAILED and no failure to hand its queued duplicates.
                    self.logger.debug(
                        f"Record {record_id} was deleted while it was being indexed; nothing to do"
                    )
                elif is_final and not store_only and await self._enrichment_still_cut_short(
                    record_id, unreadable=resuming_enrichment,
                ):
                    # Indexed, by this attempt or an earlier one, so its vectors
                    # are intact: only the enrichment failed, and the record
                    # stays searchable. An attempt that did not start as a
                    # resume takes this branch only on proof it indexed the
                    # record; a first-time indexing failure takes the branch
                    # below unchanged.
                    note(phase="enrichment")
                    # Terminal only when it ended the run: a release that failed leaves the record to stale recovery.
                    run_terminal = await self._fail_resumed_enrichment(record_id)
                elif is_final:
                    # Traceback logged once here (not on every transient retry attempt)
                    # so final, unrecoverable failures remain fully debuggable.
                    user_reason = to_user_reason(last_exception, record=record, source=source_name)
                    user_reason = with_force_reindex_note(user_reason, payload)
                    # Chosen from the exception's type, not its text (see is_password_protected).
                    terminal_status = (
                        ProgressStatus.PASSWORD_PROTECTED
                        if is_password_protected(last_exception)
                        else ProgressStatus.FAILED
                    )
                    if (refusal := too_large_refusal(last_exception)) is not None:
                        # A metrics fault must not stop the record being marked FAILED.
                        with contextlib.suppress(Exception):
                            platform_events.emit("record.storage.rejected_too_large", status=refusal.status)
                    # Before the write: it answers with the record as it is by then. A run that failed before it had any bytes says nothing
                    # about the files that wait for the same content, so they stay QUEUED and the sweep gives each its own run. With the sweep
                    # off nothing would send them: they end with this record.
                    sweep_off = messaging_env.stranded_record_republish_after_seconds <= 0
                    failed_md5 = failed_checksum(record_id, (record or {}).get("md5Checksum") if sweep_off else None)
                    try:
                        record = await self.__update_document_status(
                            record_id=record_id,
                            indexing_status=terminal_status.value,
                            # Classification does not apply to a file nobody can read; it
                            # is not a classification failure either (stats, retry button).
                            extraction_status=(
                                ProgressStatus.SKIPPED.value
                                if terminal_status is ProgressStatus.PASSWORD_PROTECTED
                                else ProgressStatus.FAILED.value
                            ),
                            reason=user_reason,
                            completion_seen=(run_seen_done,) if run_started_ms is not None else None,
                        )
                    except run_copy.RecordLeftCopy:
                        # In place of the run's own error, which would have the record given up on for content it left.
                        run_copy.end()
                        raise
                    except Exception as status_exc:
                        # A status-write failure here must not replace the
                        # exception already propagating (e.g. a terminal
                        # DocumentProcessingError or a CancelledError) with a
                        # new one that the consumer would reclassify/mishandle.
                        # The original error stays the one raised; this is a second failure.
                        log_failure(
                            self.logger, "index.status_write_failed", status_exc, level=logging.WARNING,
                            include_error_text=not quotes_content(status_exc),  # its context can be the record's own error
                        )
                        if last_exception is not None:
                            # Not "from": that would replace the error's own cause, which the consumer reads
                            # to classify it (a killed parse worker's retry). The status failure stays its context.
                            raise last_exception  # noqa: B904 - the status failure is its context on purpose
                        raise
                    # Terminal only when the status write landed: a write that did not leaves the record to stale recovery, which
                    # needs the request (it sends the record as that refresh).
                    run_terminal = record is not None
                    if record is not None and not store_only:
                        virtual_record_id = record.get("virtualRecordId")
                        if keep_old_copy.pending_of(record):
                            await self._release_pending_copy(record_id, RecordContext.from_graph_document(record).org_id)

                        # Decide duplicate handling based on error type
                        if (last_exception and
                            MessageErrorClassifier.classify_by_exception(last_exception)
                            == MessageErrorType.TERMINAL):
                            # Terminal error → content issue → fail ALL duplicates
                            self.logger.debug(
                                f"Terminal failure for record {record_id}, "
                                f"propagating failure to all queued duplicates"
                            )
                            await self._propagate_primary_failure_to_queued_duplicates(
                                record_id, virtual_record_id, user_reason,
                                run_md5=failed_md5, status=terminal_status,
                            )
                        else:
                            # Transient error exhausted retries → try next duplicate
                            self.logger.debug(
                                f"Record {record_id} failed after max retries, "
                                f"triggering next queued duplicate"
                            )
                            await self._trigger_next_queued_duplicate(record_id, virtual_record_id, run_md5=failed_md5)
                    elif record is None:
                        self.logger.debug("The status of record %s was not written by this run", record_id)
                        if not store_only:
                            await self._release_copies_of_switched_off(record_id)
                else:
                    # Clear IN_PROGRESS so the record stops counting against
                    # concurrency limits while it waits in the broker re-queue.
                    # indexingStatus becomes QUEUED (same as a newly published
                    # record); phase statuses that were mid-flight reset to
                    # NOT_STARTED. Never downgrade a status that already
                    # advanced past IN_PROGRESS (e.g. COMPLETED/EMPTY).
                    reverted = False
                    try:
                        current = await self.event_processor.graph_provider.get_document(
                            record_id, CollectionNames.RECORDS.value
                        )
                        updates = requeue_updates(current, store_only=store_only)
                        if updates:
                            updates["reason"] = retry_reason(last_exception)
                            updates["processingStartedAt"] = None
                            # Only as it was read, and on this run's copy: a record taken off it meanwhile may have been
                            # switched off, and must not be queued again.
                            seen = {"indexingStatus": current.get("indexingStatus")}
                            if (run := run_copy.held(record_id)) is not None:
                                seen |= run.expected()
                            reverted = await self.event_processor.graph_provider.update_node_fields_if_match(
                                record_id, CollectionNames.RECORDS.value, shape_status_write(updates), seen
                            )
                    except Exception as revert_exc:
                        log_failure(
                            self.logger, "index.status_write_failed", revert_exc, level=logging.WARNING,
                            include_error_text=not quotes_content(revert_exc),
                        )
                        # Preserve the exception already propagating (e.g. a
                        # CancelledError during shutdown) instead of masking
                        # it with a new one raised from this cleanup step.
                        # A hand-back is that exception: it carries the provider's wait to the consumer, which a
                        # re-raised original error would replace with the ordinary retry.
                        if not handed_back:
                            if last_exception is not None:
                                raise last_exception  # noqa: B904 - see above: the status failure is its context, not its cause
                            raise RuntimeError(
                                f"Failed to clear transient IN_PROGRESS status for {record_id}"
                            ) from revert_exc

                    if reverted:
                        self.logger.debug(
                            f"Record {record_id} failed but will retry, "
                            f"reverted IN_PROGRESS -> QUEUED"
                        )
                    else:
                        self.logger.debug(
                            f"Record {record_id} failed but will retry, not updating status to FAILED yet"
                        )
            elif record is not None and event_type != EventTypes.DELETE_RECORD.value and not store_only:
                # Update queued duplicates for ALL record types (not just FILE)
                try:
                    # Set only here: on every failure path final_row stays None on purpose, since the copy in hand predates the
                    # FAILED write and the edge-build request must re-read.
                    final_row = await self._release_queued_copies(record_id)
                except Exception:
                    note(reason="queued_copies_release_failed")  # not the skip noted above: this delivery is retried
                    raise
                await self._end_provider_rate_limit_total(record_id, record)
                run_terminal = True

            if not cancelled and record_id and event_type != EventTypes.DELETE_RECORD.value:
                await self._clean_up_replaced_copy(record_id, record)

            if run_terminal and not cancelled and record_id and refresh_run is not None:
                # After the terminal status write above: the run clears the request it saw, then reads the record for one
                # made while it ran (the walk writes the request and then reads the status; this writes the status and
                # then reads the request, so at least one of the two sees the other).
                await self._end_refresh_run(record_id, refresh_run, payload)

            # Outside both branches above, because a repo's last file is as
            # likely to end FAILED or EMPTY as COMPLETED and only the success
            # branch is reached from there. Skipped on cancellation: the record
            # stays IN_PROGRESS for redelivery, so the repo is not drained and
            # this would be graph I/O during an unwind. Skipped for a record in
            # the trash too, which is drained like a missing one.
            if not cancelled and not held_for_delete and not held_for_refresh and not skip_pending and not in_trash and not parse_now_refused and not store_only:
                await self._request_code_edge_build_if_repo_drained(record_id, record, final=final_row)

            # Last, so every status write above is shaped by the run.
            end_run()
            end_attempt()
            run_copy.end()
            end_previous_rows()
            replay_set.end_delivery()

    async def __update_document_status(
        self,
        record_id: str,
        indexing_status: str,
        extraction_status: str,
        reason: str | None = None,
        completion_seen: tuple[int | None] | None = None,
    ) -> dict|None:
        """Update document status in database.

        With ``completion_seen`` (the record's ``lastIndexTimestamp`` when the run began, in a 1-tuple) the write is
        refused when that stamp has changed since: a run that stalled past its lease must not mark FAILED a record a
        newer run of it has indexed meanwhile.

        A status given by a run applies only while the record is on the run's copy (``run_copy``). When the record was
        taken off it and waits for a new copy, ``RecordLeftCopy`` has the event delivered again. A record whose indexing was
        switched off during the run, on the same copy, stays off (None)."""
        record = await self.event_processor.graph_provider.get_document(
            record_id, CollectionNames.RECORDS.value
        )
        if not record:
            self.logger.error(f"Record {record_id} not found for status update")
            return None

        if record.get("extractionStatus") == ProgressStatus.COMPLETED.value:
            extraction_status = ProgressStatus.COMPLETED.value
        updates = {
            "indexingStatus": indexing_status,
            "extractionStatus": extraction_status,
            "processingStartedAt": None,
            **chain_end_fields(indexing_status),
        }
        # Mirror the terminal status onto parsingStatus, but never
        # downgrade a parse that already completed in this attempt.
        if record.get("parsingStatus") == ProgressStatus.IN_PROGRESS.value:
            updates["parsingStatus"] = indexing_status

        if reason:
            updates["reason"] = reason
        if indexing_status == ProgressStatus.FAILED.value:
            updates["failedAt"] = get_epoch_timestamp_in_ms()
        # Each of these statuses ends a record's wait on a rate limit.
        if is_deferred(record) and not store_only_active():
            updates.update(cleared_deferral())
        if messaging_env.record_deferral_fields_write and record.get(RATE_LIMITED_SINCE_MS_FIELD) is not None:
            updates[RATE_LIMITED_SINCE_MS_FIELD] = None

        # In the write itself, not only on the read above: a newer run that completes, or a drop of the copy this run was
        # indexing, between the two must not be overwritten.
        conditions: list[Cond] = []
        if completion_seen is not None:
            (seen,) = completion_seen
            conditions.append(Cond("lastIndexTimestamp", IS_NULL) if seen is None else Cond("lastIndexTimestamp", NULL_OR_EQ, seen))
        by_content = follows_its_content(record.get("connectorName"))
        if by_content and names_another_text(record_id, record):
            self.logger.info("The content of record %s was replaced while it was indexed; its status is left to the new content's event", record_id)
            return None
        if (run := run_copy.held(record_id)) is not None:
            run_copy.raise_if_dropped(record_id, record)
            conditions.append(Cond("virtualRecordId", EQ, run.vrid) if run.vrid else Cond("virtualRecordId", IS_NULL))
            if not store_only_active():  # such a run writes no status
                if run_copy.switched_off_since(record_id, record):
                    self.logger.info("Indexing of record %s was switched off while it ran; it stays off", record_id)
                    return None
                stored = record.get("indexingStatus")
                conditions.append(Cond("indexingStatus", EQ, stored) if stored else Cond("indexingStatus", IS_NULL))
        if conditions:
            graph = self.event_processor.graph_provider
            if not all(holds(cond, record) for cond in conditions):
                self.logger.info("Record %s was indexed by a newer run; its status is left as it is", record_id)
                return None
            fields = shape_status_write(updates)
            if by_content:
                written = await write_end(graph, record_id, fields, conditions)
            else:
                written = await graph.update_node_fields_if(record_id, CollectionNames.RECORDS.value, fields, conditions)
            if not written:
                if run is not None:
                    current = await graph.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True) or {}
                    if not (by_content and names_another_text(record_id, current)):
                        run_copy.raise_if_dropped(record_id, current)
                self.logger.info("Record %s was indexed by a newer run, given another status, or is gone; its status is left as it is", record_id)
                return None
            if not store_only_active():
                run_copy.status_stored(record_id)
            self.logger.debug(f"Updated document status for record {record_id}")
            return record
        fields = shape_status_write(updates)
        if by_content:
            success = await write_end(self.event_processor.graph_provider, record_id, fields)
        else:
            success = await self.event_processor.graph_provider.update_node(record_id, CollectionNames.RECORDS.value, fields)
        if not success:
            self.logger.warning(
                "Failed to update document status for record %s - record may not exist",
                record_id,
            )
            return None
        self.logger.debug(f"Updated document status for record {record_id}")
        return record

    async def _download_from_signed_url(
        self, signed_url: str, record_id: str, doc: dict, from_route: bool = False,
        max_bytes: int | None = None,
    ) -> bytes | SpoolHandle | None:
        """
        Download file from signed URL with exponential backoff retry

        Args:
            signed_url: The signed URL to download from
            record_id: Record ID for logging
            doc: Document object for status updates

        Returns:
            The file content as bytes below the spool threshold; a ``SpoolHandle`` (the body is a file on disk,
            and the caller releases it) at or above it. Nothing is kept across a retry back-off.

        Raises:
            SpoolFullRequeue: the spool volume or its budget is full (the record waits, never counted against it).
            SpoolBodyTooLarge: a body of unknown length outgrew the whole spool budget.
        """
        chunk_size = 1024 * 1024 * 3  # 3MB chunks
        max_retries = 3
        base_delay = 1  # Start with 1 second delay
        size_hint = doc.get("sizeInBytes") if isinstance(doc, dict) else None
        size_hint = size_hint if isinstance(size_hint, int) and size_hint > 0 else None

        timeout = aiohttp.ClientTimeout(
            total=1200,  # 20 minutes total
            connect=120,  # 2 minutes for initial connection
            sock_read=1200,  # 20 minutes per chunk read
        )

        for attempt in range(max_retries):
            delay = base_delay * (2**attempt)  # Exponential backoff
            sink = BodySink(size_hint=size_hint)
            total_size = 0
            try:
                async with aiohttp.ClientSession(**aiohttp_tracing("storage"), timeout=timeout) as session:
                    try:
                        async with session.get(signed_url) as response:
                            if response.status != HttpStatusCode.SUCCESS.value:
                                raise aiohttp.ClientError(
                                    f"Failed to download file: {response.status}"
                                )

                            content_length = response.headers.get("Content-Length")
                            if (
                                max_bytes is not None and content_length and content_length.isdigit()
                                and int(content_length) > max_bytes
                            ):
                                raise ResponseTooLargeError(max_bytes)
                            if content_length:
                                self.logger.debug(
                                    f"Expected file size: {int(content_length) / (1024*1024):.2f} MB"
                                )
                            # Decided here, before any byte: a body at or above the threshold goes to a file.
                            await sink.begin(int(content_length) if content_length and content_length.isdigit() else None)

                            last_logged_size = 0
                            log_interval = chunk_size

                            self.logger.debug("Starting chunked download...")
                            try:
                                async for chunk in response.content.iter_chunked(
                                    chunk_size
                                ):
                                    await sink.write(chunk)
                                    total_size += len(chunk)
                                    if max_bytes is not None and total_size > max_bytes:
                                        raise ResponseTooLargeError(max_bytes)
                                    if total_size - last_logged_size >= log_interval:
                                        self.logger.debug(
                                            f"Total size so far: {total_size / (1024*1024):.2f} MB"
                                        )
                                        last_logged_size = total_size
                            except IOError as io_err:
                                raise aiohttp.ClientError(
                                    f"IO error during chunk download: {str(io_err)}"
                                ) from io_err

                    except aiohttp.ServerDisconnectedError as sde:
                        raise aiohttp.ClientError(f"Server disconnected: {str(sde)}") from sde
                    except aiohttp.ClientConnectorError as cce:
                        raise aiohttp.ClientError(f"Connection error: {str(cce)}") from cce

                # Both contexts have exited: only now does the body become the caller's. A cancel or an error while
                # they closed finds the sink still owning the file, and the ``finally`` below removes it.
                file_content = sink.finish()
                self.logger.debug(
                    f"Download complete. Total size: {total_size / (1024*1024):.2f} MB"
                )
                return file_content

            except SpoolFull as full:
                # No room is queue time, not a failure of the file: back in line with no attempt counted, and
                # never answered with the body in memory (a full disk would grow the process without bound).
                sink.discard()
                raise SpoolFullRequeue(
                    f"{record_id}: the indexing spool has no room", delay_s=REQUEUE_DELAY_S,
                ) from full
            except (aiohttp.ClientError, asyncio.TimeoutError, IOError) as e:
                # The partial body goes before the back-off: no buffer or file is kept while this waits.
                sink.discard()
                error_type = type(e).__name__
                self.logger.warning(
                    f"Download attempt {attempt + 1} failed with {error_type}: {error_text(e)}. "
                    f"Retrying in {delay} seconds..."
                )

                if attempt == max_retries - 1:  # Last attempt failed
                    raise Exception(
                        f"Download failed after {max_retries} attempts. "
                        f"Error: {error_type} - {str(e)}. File id: {record_id}"
                    ) from e
                await asyncio.sleep(delay)
            finally:
                # A cap crossed, a cancel, any other error: the partial body is removed on every way out.
                # After a successful finish() the sink owns nothing, so this is a no-op then.
                sink.discard()
