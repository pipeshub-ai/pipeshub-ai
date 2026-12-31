import asyncio
import bisect
import contextlib
import itertools
import json
import logging
import math
import os
import re
import threading
import time
import uuid
import weakref
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import CancelledError as FuturesCancelledError
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as futures_wait
from dataclasses import dataclass
from logging import Logger
from typing import TYPE_CHECKING, Any, Optional, override

from pydantic import ValidationError

from app import platform_events
from app.capacity.classes import CostClass
from app.core.envelope import (
    EnvelopeRejected,
    ctx_of,
    decode_message,
    late_fields,
    open_stream_message,
)
from app.core.org_context import bind_optional, spawn_detached
from app.modules.indexing.embed_resume import stamp_delivery_id
from app.modules.indexing.record_progress import (
    begin_progress,
    end_progress,
    new_progress,
)
from app.modules.parse_engine import wiring
from app.modules.pipeline.leases import run_holding_record_lease
from app.services.distributed.interface import IDistributedLeaseManager, IRetryTracker
from app.services.messaging import broker_events, dead_letters, record_budget
from app.services.messaging import consumer_concurrency as concurrency
from app.services.messaging.backpressure import BackpressureEpisode
from app.services.messaging.config import (
    IndexingEvent,
    IndexingMessageHandler,
    RedisStreamsConfig,
    StreamMessage,
    Topic,
    compute_retry_backoff_seconds,
    messaging_env,
)
from app.services.messaging.connector_off import (
    ConnectorOffFilter,
    describe_connector_off,
    settle_connector_off,
)
from app.services.messaging.dependency_outage import OUTAGE_FIELDS
from app.services.messaging.disposition import (
    AbandonedMessageSink,
    describe_message,
    keep_stale_delete,
    notify_abandoned,
)
from app.services.messaging.distributed_concurrency import DistributedLeaseSet
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
from app.services.messaging.interface.consumer import IMessagingConsumer
from app.services.messaging.interface.producer import IMessagingProducer
from app.services.messaging.lanes.assignment import (
    lane_meta_key,
    read_lane_map,
    write_lane_count,
)
from app.services.messaging.lanes.backlog import (
    LaneBacklog,
    StalePending,
    redis_lanes_for_key,
)
from app.services.messaging.lanes.hash_router import RedisLaneRouter
from app.services.messaging.lease import LeaseRenewer
from app.services.messaging.membership import register_group
from app.services.messaging.message_log import LoopFailures, bound_message
from app.services.messaging.precision_check import PrecisionHandBack, counted
from app.services.messaging.redis_streams.backlog import (
    PendingBounds,
    read_stream_backlog_detail,
)
from app.services.messaging.redis_streams.retention import (
    DEFAULT_INTERVAL_SECONDS,
    LEADER_KEY,
    StreamRetention,
    external_streams,
    retained_streams,
    run_retention_loop,
)
from app.services.messaging.redis_streams.stream_read_planner import StreamReadPlanner
from app.services.messaging.scheduling.drr_scheduler import DRRScheduler
from app.services.messaging.scheduling.interface import (
    EnqueueResult,
    FairnessKey,
    FairnessKeyExtractor,
    FairSchedulerConfig,
    IndexingFairness,
    WeightProvider,
)
from app.services.messaging.scheduling.key_extractors import (
    CompositeKeyExtractor,
    TieredKeyExtractor,
)
from app.services.messaging.scheduling.slot_share import SlotShare, SlotSharePlan
from app.services.messaging.storage_protocol import tagged
from app.services.redis.config import ClientOptions, RedisConnectionConfig
from app.services.redis.connection_provider_factory import get_redis_provider
from app.services.resource_governor import ParseTier, Pool
from app.utils import error_class
from app.utils import indexing_timing as timing
from app.utils.cpu_offload import offload_if_large
from app.utils.error_class import error_text, log_failure, logged_level, quotes_content
from app.utils.logging_fields import log_fields
from app.utils.loop_lag_monitor import LoopLagMonitor, loop_lag_monitor_from_env
from app.utils.request_context import (
    context_from_envelope,
    run_in_context,
)

if TYPE_CHECKING:
    from app.services.messaging.backpressure import BackpressureCoordinator
    from app.services.messaging.lanes.assignment import LaneEntry
    from app.services.messaging.worker_loop import WorkerLoop
    from app.services.redis.connection_provider import IRedisConnectionProvider
    from app.services.redis.connection_provider import RedisClient as Redis
    from app.services.resource_governor import ResourceGovernor

_BUSYGROUP_ERROR = "BUSYGROUP"
_WAITS_CONSUMER_IDS = itertools.count(1)
_STREAM_TYPE = "stream"
# ``record-events.3`` -- a lane stream, as opposed to its base topic.
_LANE_SUFFIX = re.compile(r"\.\d+$")
# Sentinel CompositeKeyExtractor uses for an absent fairness field.
_DEFAULT_KEY_LEVEL = "__default__"
# Pending-list inspection: held entries occupy the head of the list, so the
# scan has to be able to page past them to find genuinely unrecovered work.
_PENDING_SCAN_PAGE = 100
# A heavy entry buffered here, unable to start because every heavy permit is out, is handed back to the
# stream once it has waited this long, so a replica with free permits can take it (see __shed_heavy_overflow).
_HEAVY_SHED_AFTER_SECONDS = 10.0
_HEAVY_SHED_EVERY_SECONDS = 5.0
_HEAVY_SHED_DELAY_SECONDS = 15.0
# An entry is handed back at most this many times: past it the pod keeps it, so a fleet whose every heavy pool is out
# does not move one entry around the stream (and behind newer work) for as long as it is saturated.
_HEAVY_SHED_MAX_PER_ENTRY = 3
# How long a pod's published count of free heavy permits stays readable. A pod that stopped publishing is not counted.
_HEAVY_FREE_TTL_SECONDS = 20
# A pod publishes again at least this often (a heartbeat), and at once whenever a heavy permit is taken or given back.
_HEAVY_FREE_HEARTBEAT_SECONDS = 5.0
# Entries handed to a peer are counted against its reported free permits for this long (a copy waits out its hand-back
# delay before the peer may start it), unless the peer's report shows it has taken them.
_HEAVY_SHED_OUTSTANDING_SECONDS = 3 * _HEAVY_SHED_DELAY_SECONDS
# How often the age of the oldest event not yet finished is read from the broker, and the age past which it is warned about.
_QUEUE_AGE_REFRESH_SECONDS = 15.0
# How many unread entries each refresh looks at. A hand-back keeps the time it first queued, so an old one can sit
# behind newer ids; the scan is bounded, so one further back than this is not seen until it is read.
_QUEUE_AGE_UNREAD_SCAN = 100
# The same bound for the entries a stopped consumer left pending, per consumer and stream.
_QUEUE_AGE_PENDING_SCAN = 100
_QUEUE_AGE_WARN_SECONDS = 300.0
_QUEUE_AGE_WARN_EVERY_SECONDS = 60.0
_PENDING_SCAN_MAX_PAGES = 20
_MESSAGE_VALUE_FIELD = "value"
_MAIN_LOOP_OP_TIMEOUT = 5.0
# How often the retry-backoff wait re-checks self.running, so a shutdown
# request can interrupt a long (up to 300s) wait instead of holding an
# active-future slot for the full delay (see __delay_if_retry_not_ready).
_DELAY_POLL_INTERVAL_SECONDS = 1.0
# The longest the fair loop waits for a finished delivery before looking again, while
# buffered work waits for capacity; it bounds what no finish signals (a retry coming due).
# Also the block of a read that takes only some lanes (either loop): the others may hold work.
_BUSY_BLOCK_MS = 50
# The longest either loop waits for a finish while backpressure holds reads.
_BACKPRESSURE_WAIT_SECONDS = 0.5
# Pending entries this consumer is not holding are looked for this often
# while it reads (see __recover_while_reading), and at most this many are
# taken back per look. The batch matches __recovery_claim_budget's cap.
_RECOVERY_INTERVAL_SECONDS = 1.0
# How often the read loop asks whether producers have given an org a new lane (the lane map's ``laneCount``).
_NEW_LANES_INTERVAL_SECONDS = 5.0
_RECOVERY_BATCH = 10
# XAUTOCLAIM looks at up to COUNT x 10 pending entries per call (Redis docs).
_XAUTOCLAIM_SCAN_FACTOR = 10
# Entries another consumer left idle past the claim time are taken over while
# reading, at most this many per look (see __reclaim_while_reading).
_RECLAIM_PER_LOOK = 500
_RECLAIM_PAGE = 100
# Entries recovery failed to hand on, remembered for another try.
_UNHANDED_LIMIT = 1000
_RECLAIM_LOG_EVERY_SECONDS = 60.0
# An entry whose record is busy waits for it (see _claim_record_or_wait). A
# wait on this process's own run of the record ends when that run releases
# it; this bound only covers a release that never reaches a waiter (the woken
# sibling was acknowledged or taken elsewhere before it ran).
_RECORD_WAIT_RECHECK_SECONDS = 60.0
# A record lease held by another process has no release to listen for, so
# the entry is retried after the lease wait, doubling up to this.
_RECORD_LEASE_RETRY_MAX_SECONDS = 300.0
# Ids only, no payloads (about 100 bytes each). Past it an entry is left as
# before: pending, and offered again by recovery.
_RECORD_WAIT_LIMIT = 10_000
# Ids per XCLAIM when refreshing ownership, so a long waiting list is never
# one command big enough to stall Redis.
_REFRESH_CLAIM_CHUNK = 500
# Any larger and the lease back-off is past its 5 min cap anyway.
_RECORD_LEASE_BACKOFF_MAX_EXPONENT = 16
_RECORD_WAIT_LIMIT_LOG_EVERY_SECONDS = 60.0
# Recovery leaves 1/N of the buffer free for new events (__buffer_headroom).
_RECLAIM_HEADROOM_DIVISOR = 4
# Checked and removed in one step: a consumer that reads between a separate
# check and XGROUP DELCONSUMER would have those entries dropped from the
# pending list, and nothing would deliver them again. 1 when removed.
# Reasserts ownership of an entry only if it is still pending under this
# consumer: a peer's claim between the read-only scan that found it and this
# would otherwise be taken back. JUSTID, so no delivery is counted. 1 if done.
_REASSERT_OWN_SCRIPT = """
local entry = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[3], ARGV[3], 1)[1]
if not entry or entry[2] ~= ARGV[2] then
    return 0
end
redis.call('XCLAIM', KEYS[1], ARGV[1], ARGV[2], 0, ARGV[3], 'JUSTID')
return 1
"""
# Resets the idle time of the given entries still pending under this
# consumer, and only those (JUSTID, so no delivery is counted). Returns the
# ids refreshed: an id it leaves out was acknowledged, trimmed, or claimed by
# a peer, which keeps it. With ARGV[3] = '1' an entry whose body is gone is
# left out too: before Redis 7, XCLAIM still returns such an id (7 drops it
# from the pending list), and a wait refreshed on one would be kept for as
# long as its record's run, holding a wait place for an entry with nothing
# left to process. Own-pending recovery acknowledges it instead.
_REFRESH_OWN_SCRIPT = """
local args = {KEYS[1], ARGV[1], ARGV[2], 0}
for i = 4, #ARGV do
    local entry = redis.call('XPENDING', KEYS[1], ARGV[1], ARGV[i], ARGV[i], 1)[1]
    if entry and entry[2] == ARGV[2] and (
        ARGV[3] ~= '1' or #redis.call('XRANGE', KEYS[1], ARGV[i], ARGV[i], 'COUNT', 1) > 0
    ) then
        args[#args + 1] = ARGV[i]
    end
end
if #args == 4 then
    return {}
end
-- Last in the call: Lua passes only the first value of an unpack() that
-- is followed by another argument.
args[#args + 1] = 'JUSTID'
return redis.call('XCLAIM', unpack(args))
"""
_REMOVE_STOPPED_CONSUMER_SCRIPT = """
for _, consumer in ipairs(redis.call('XINFO', 'CONSUMERS', KEYS[1], ARGV[1])) do
    local info = {}
    for i = 1, #consumer, 2 do info[consumer[i]] = consumer[i + 1] end
    if info['name'] == ARGV[2] then
        if tonumber(info['pending']) == 0 and tonumber(info['idle']) > tonumber(ARGV[3]) then
            redis.call('XGROUP', 'DELCONSUMER', KEYS[1], ARGV[1], ARGV[2])
            return 1
        end
        return 0
    end
end
return 0
"""
# A consumer silent for this many claim windows has stopped: a live one polls
# every few seconds and refreshes what it holds every third of a window.
_STOPPED_CONSUMER_CLAIM_WINDOWS = 10
_STOPPED_CONSUMER_MIN_MS = 60_000
# A held entry whose ownership was last confirmed this fraction of the
# idle-claim window ago has missed a refresh (they run every third of it),
# so a peer may be about to claim it (see __release_entries_at_risk).
_AT_RISK_FRACTION = 2 / 3


def _headroom(capacity: int) -> int:
    """Places of ``capacity`` recovery leaves free: none below the divisor, so a
    tiny buffer is never kept entirely free and recovery always progresses."""
    if capacity < _RECLAIM_HEADROOM_DIVISOR:
        return 0
    return max(1, capacity // _RECLAIM_HEADROOM_DIVISOR)


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def _number(value: object, default: float, bad: float | None = None) -> float:
    """A payload field read as a number: *default* when it is absent, *bad* (else *default*) when it is not a number, so a
    malformed value never raises."""
    if value is None or value == "":
        return default
    fallback = default if bad is None else bad
    if isinstance(value, bool):
        return fallback
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    return result if result == result else fallback  # NaN is not a number


def _payload_of(fields: Mapping[Any, Any]) -> dict[str, Any]:
    """The payload of a stream entry (``{"value": json}``), or ``{}`` when it is not readable."""
    try:
        raw = fields.get("value", fields.get(b"value"))
        payload = json.loads(_text(raw)).get("payload")
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _entry_order(message_id: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in message_id.split("-"))
    except ValueError:
        return (0,)


@dataclass(slots=True)
class _RecordWait:
    """A pending entry this consumer keeps, and does not offer again, until
    its record is free.

    ``due_at`` (monotonic) is when recovery may offer it again: the recheck
    bound for a wait on this process's own run of the record, which that
    run's release brings forward to now; a growing delay for a record lease
    held by another process.
    """

    record_key: str
    on_lease: bool
    due_at: float
    parked_at: float
    parks: int = 1
    # Leases lost in a row. Apart from parks, which a wait on a sibling in
    # this process resets: the back-off would otherwise drop to its base
    # every time a local sibling came between two lost leases.
    lease_losses: int = 0
    # Woken by its record's release: the one waiter recovery may offer.
    woken: bool = False
    # Its run holds the record and is on the way to the lease; in flight.
    running: bool = False
    # Last refresh that found it still pending here.
    confirmed_at: float = 0.0
    # When the event first queued (epoch ms): a parked entry is not started, so it counts in the queue age.
    enqueued_ms: float = 0.0


class _RecordWaiters:
    """One record's waits, kept so that whether a wait is due costs O(1).

    ``local`` holds the waits on this process's own run, oldest entry first
    (only the oldest may come due on its own); ``lease`` the waits on a lease
    held elsewhere and not running, oldest first (a local waiter behind one is
    not due); ``active`` the woken or running ones (while there is one, no
    other is due). Asked of every entry a
    recovery scan meets, a sort of the record's waits each time made a scan
    over one record's thousands of waiters quadratic.
    """

    __slots__ = ("keys", "local", "lease", "active")

    def __init__(self) -> None:
        self.keys: set[tuple[str, str]] = set()
        self.local: list[tuple[tuple[int, ...], str, tuple[str, str]]] = []
        self.lease: list[tuple[tuple[int, ...], str, tuple[str, str]]] = []
        self.active: set[tuple[str, str]] = set()


class RedisAcknowledgementError(RuntimeError):
    """The stream entry could not be confirmed as acknowledged."""


def _requeue_step(error: BaseException) -> str:
    """Which half of a re-queue failed: the replacement's send, or the ack of the original once the replacement was sent."""
    return "ack_failed" if isinstance(error, RedisAcknowledgementError) else "requeue_failed"


class IndexingRedisStreamsConsumer(IMessagingConsumer):
    """Redis Streams consumer with nested concurrency control for indexing.

    MAX_CONCURRENT_INDEXING bounds active handlers across the full pipeline;
    MAX_CONCURRENT_PARSING further bounds parsing within that active set.
    Uses RetryManager for failure-based retry counting (Redis times_delivered
    counts every read/delivery, not actual processing failures).
    Error classification is based purely on exception type, not database status.
    Pending messages (failed retries) are processed only when no new messages
    arrive (idle-based retry).
    """

    def __init__(
        self,
        logger: Logger,
        config: RedisStreamsConfig,
        retry_manager: IRetryTracker | None = None,
        producer: IMessagingProducer | None = None,
        concurrency_manager: IDistributedLeaseManager | None = None,
        governor: Optional["ResourceGovernor"] = None,
        backpressure_coordinator: Optional["BackpressureCoordinator"] = None,
        fair_scheduler_config: FairSchedulerConfig | None = None,
        key_extractor: FairnessKeyExtractor | None = None,
        weight_provider: WeightProvider | None = None,
        disposition_sink: Optional[AbandonedMessageSink] = None,
        provider: "IRedisConnectionProvider | None" = None,
        connector_off_filter: ConnectorOffFilter | None = None,
        precision_filter: PrecisionHandBack | None = None,
        stage_admission: "concurrency.StageAdmission | None" = None,
        priority_lane: "concurrency.PriorityLane | None" = None,
        worker: "WorkerLoop | None" = None,
        fairness: IndexingFairness | None = None,
        stream_ages: "Callable[[], Awaitable[Mapping[str, int]]] | None" = None,
    ) -> None:
        self._fairness = fairness
        self._stream_ages = stream_ages
        self.logger = logger
        self.config = config
        if config:
            register_group(config.group_id, list(config.topics))
        self._provider: "IRedisConnectionProvider" = provider or get_redis_provider(
            RedisConnectionConfig.from_redis_config(config)
        )
        self._planner = StreamReadPlanner(self._provider)
        # PEL ownership is keyed by consumer name; sharing one across replicas
        # lets one process re-read another process's still-active messages.
        self.consumer_name = f"{tagged(config.client_id)}-{uuid.uuid4().hex}"
        self.retry_manager = retry_manager
        # Told about every message this consumer gives up on, before the XACK
        # that makes it unrecoverable — see disposition.AbandonedMessageSink.
        self.disposition_sink = disposition_sink
        # Settles, as they are read, the events the handler would only skip
        # because their connector is off or gone -- see connector_off.py.
        self.connector_off_filter = connector_off_filter
        self.precision_filter = precision_filter
        self.producer = producer
        self.concurrency_manager = concurrency_manager
        # When set, node-local parsing/indexing admission is delegated to the
        # ResourceGovernor's adaptive gates instead of the static semaphores
        # below (see consumer_concurrency.acquire_parsing_slot/index_ceiling).
        self.governor = governor
        if stage_admission is not None and governor is not None:
            raise ValueError("a pipeline-stage consumer admits through its own limit, not a governor")
        self.stage_admission = stage_admission
        if priority_lane is not None and stage_admission is not None:
            raise ValueError("a consumer is a pipeline stage or the priority lane, not both")
        # How long this consumer's records wait for the cluster lease, as the governor's record tick reads it; stopped in ``stop``.
        self._unwatch_lease_wait = governor.watch_lease_wait(concurrency.HostLeaseWait(self)) if governor is not None else (lambda: None)
        # The consumer of the priority topic: reads past the backlog, on caps of its own.
        self.priority_lane = priority_lane
        # Shared by every indexing consumer in the process (see WorkerLoop); None runs a loop of
        # this consumer's own.
        self._shared_worker = worker
        # Shared with the ParsingClient/DoclingClient/EmbeddingServerEmbeddings
        # instances that this consumer's records flow through — see
        # app.services.messaging.backpressure. Reading is paused whenever one
        # every record calls last saw a 429+Retry-After (a Docling one holds
        # only Docling's records at dispatch), instead of pulling more work a
        # saturated downstream would just reject again.
        self.backpressure_coordinator = backpressure_coordinator
        self._downstream_backpressure_active = False
        self._distributed_log_times: dict[str, float] = {}
        self.redis: Redis | None = None
        self.running = False
        self.consume_task: asyncio.Task | None = None
        self._retention_task: asyncio.Task | None = None
        self.worker_executor: ThreadPoolExecutor | None = None
        self.worker_loop: asyncio.AbstractEventLoop | None = None
        self.worker_loop_ready = threading.Event()
        # Guards publishing worker_loop against a concurrent stop request, so
        # a stop that arrives before the loop exists is not lost.
        self._worker_loop_lock = threading.Lock()
        self._worker_stop_requested = False
        self.main_loop: asyncio.AbstractEventLoop | None = None
        # Legacy fallback only: unused (stay None) once a governor is set.
        self.parsing_semaphore: asyncio.Semaphore | None = None
        self.indexing_semaphore: Any = None
        # One renewer for every lease this process holds, started on the
        # worker loop beside the records it guards (see lease.LeaseRenewer).
        self.lease_renewer: LeaseRenewer | None = None
        self.loop_lag_monitor: LoopLagMonitor | None = None
        self.message_handler: IndexingMessageHandler | None = None
        self._active_futures: set[Future[bool]] = set()
        self._futures_lock = threading.Lock()
        self._record_tasks = concurrency.RecordTasks()
        self.gate_waiters = concurrency.GateWaiters()
        # Read-only counts of records waiting at each admission stage (see consumer_concurrency).
        from app import edition_services

        self.admission_backlog = edition_services.admission_backlog()
        if fairness is not None and fairness.observer is not None:
            self.admission_backlog.observer = fairness.observer
        self._suspects_waiting = 0
        self._backpressure_active = False
        self._backpressure_episode = BackpressureEpisode()
        self._consecutive_empty_polls = 0
        # Set (on the main loop) whenever a dispatched task ends: the only event that frees
        # the capacity buffered work waits for. Made again in start(): an Event binds to its loop.
        self._finished = asyncio.Event()
        # Deliveries ended so far (counted on the worker thread, under _futures_lock) and the count the dispatch
        # phase last looked at: a finish whose hand-off to the main loop has not run yet still counts.
        self._finishes = 0
        self._finishes_seen = 0
        self._idle_threshold = 3  # Drain pending after N consecutive empty polls
        # (stream, entry id): Redis entry ids are only unique within one
        # stream, and lane streams are written in the same milliseconds, so
        # an id alone can name entries of two lanes. The stream is "" when a
        # caller does not know it.
        self._in_flight_message_ids: set[tuple[str, str]] = set()
        # Keyed by recordId, not by entry id. Two entries can carry the same
        # record -- the original and one the stranded sweep re-published -- and
        # the message-id set above cannot see that they are the same work.
        self._in_flight_record_ids: set[str] = set()
        self._in_flight_lock = threading.Lock()
        # Entries waiting for their record, by (stream, entry id), under
        # _in_flight_lock: a delivery that finds its record busy parks here
        # in the same step as the check, and a run releasing a record wakes
        # a waiter in the same step as the release (see _claim_record_or_wait).
        self._record_waits: dict[tuple[str, str], _RecordWait] = {}
        # Names this consumer in the record-wait events: never reused, unlike id().
        self._waits_consumer_id = next(_WAITS_CONSUMER_IDS)
        # A consumer dropped without stop() must still leave the process's total, so its collection is
        # announced. The finalizer runs on whatever thread a collection happens on, possibly one already
        # inside a lock: a listener of this event only notes it.
        weakref.finalize(
            self, platform_events.emit, "indexing.consumer.discarded", broker="redis", consumer_id=self._waits_consumer_id,
        ).atexit = False
        # The same waits by record, so a release finds its waiters without
        # walking every wait.
        self._record_waiters: dict[str, _RecordWaiters] = {}
        self._record_wait_limit_logged_at = 0.0
        # Lanes whose tracked ids were last checked against the pending list
        # (__tracked_ids_may_be_stale), monotonic.
        self._tracked_checked_at: dict[str, float] = {}
        # Held by a record whose last attempt never finished, so such records
        # run one at a time: when the process dies again, the record that
        # took it down is the only suspect in flight. Used on the worker loop.
        self._suspects = asyncio.Lock()

        # Absent config disables fair scheduling and keeps this consumer on
        # the exact pre-existing FIFO code path -- only MessagingFactory
        # (the production wiring point) resolves the env-driven OSS default,
        # so tests/call sites that construct this class directly are
        # unaffected unless they opt in explicitly.
        self.fair_scheduler_config = fair_scheduler_config or FairSchedulerConfig(
            enabled=False
        )
        entity_extractor: FairnessKeyExtractor = key_extractor or CompositeKeyExtractor(
            fields=self.fair_scheduler_config.key_fields
        )
        # The tier level is appended here rather than by the factory because
        # it depends on this consumer's governor (a collapsed light budget
        # routes every record to heavy) -- see consumer_concurrency.dispatch_tier.
        self.key_extractor: FairnessKeyExtractor = (
            TieredKeyExtractor(entity_extractor, tier_of=self._dispatch_tier_name)
            if self.fair_scheduler_config.tier_level
            else entity_extractor
        )
        self.weight_provider = weight_provider
        self._scheduler: (
            DRRScheduler[tuple[str, str, dict[str, str], StreamMessage, float]] | None
        ) = None
        # Entries this consumer already owns in its PEL but had no buffer
        # room for. They are re-offered at the top of every read iteration:
        # leaving them for _drain_pending would strand them, because that
        # only runs after several consecutive *empty* polls, which never
        # happens during the sustained backlog this scheduler exists for.
        self._deferred_entries: deque[
            tuple[str, str, dict[str, str], StreamMessage, FairnessKey, float]
        ] = deque()
        # Entries this consumer already holds: buffered in the scheduler or
        # parked for want of room. They stay un-ACKed in the pending list by
        # design, so the recovery path would otherwise claim them again while
        # they wait.
        # (stream, entry id), for the same reason as the in-flight set.
        self._held_entries: set[tuple[str, str]] = set()
        self._last_heavy_shed = 0.0
        # Free heavy permits this pod last published, when, and whether a permit moved since (see __publish_heavy_free).
        self._heavy_free_dirty = True
        self._heavy_free_published: tuple[int, float] = (-1, 0.0)
        # Per peer: the free permits it last reported, how many entries this pod has handed back against that report and
        # not yet seen it take, and when the last of them was handed back.
        self._shed_sent: dict[str, tuple[int, int, float]] = {}
        # Age of the oldest event of this consumer's lanes that has not started (seconds), per lane;
        # refreshed by __refresh_queue_age and read, without blocking, by queue_age().
        # Tasks spawned and not yet admitted at the index gate: (stream, id) -> when the event first queued (ms).
        self._dispatched: dict[tuple[str, str], float] = {}
        # Of those, the ones sleeping out a retry delay in their task: (stream, id) -> when it ends (epoch seconds).
        self._dispatched_not_before: dict[tuple[str, str], float] = {}
        self._queue_age_bad_env_warned = False
        self._queue_age_by_lane: dict[str, float] = {}
        self._queue_age_read_at = 0.0
        self._queue_age_warned_at = 0.0
        # Lanes that returned entries on the most recent read. Skipping a
        # blocked lane is only sound while some *other* lane is actually
        # producing; an idle lane is not an alternative source of work.
        self._lanes_with_data: set[str] = set()
        # Position in config.topics after the last lane a read with less room than lanes took.
        self._read_offset = 0
        self._last_ownership_refresh = 0.0
        # When each stream's held entries last had their ownership confirmed
        # (monotonic). An entry is only released when this goes stale.
        self._ownership_confirmed_at: dict[str, float] = {}
        # Read-phase recovery: when it last looked, and which lane it
        # starts from next.
        self._last_recovery = 0.0
        self._recovery_lane_offset = 0
        # The lane count of each laned topic as last read from the lane map, and when the read loop last asked.
        self._lane_counts: dict[str, int] = {}
        self._new_lanes_checked = 0.0
        # Reclaim while reading: when it last looked, whether that look found
        # anything, and the lane it starts from.
        self._last_reclaim = 0.0
        self._reclaim_found = True
        self._reclaim_lane_offset = 0
        self._reclaimed_unlogged = 0
        self._reclaim_logged_at = 0.0
        # Entries recovery failed to hand on, left pending under this consumer
        # (see __remember_unhanded); insertion-ordered, oldest first.
        self._unhanded: dict[tuple[str, str], None] = {}
        # Of those, ids whose entry is gone: they need only an XACK, no room.
        self._unacked_gone: dict[tuple[str, str], None] = {}
        self._last_unhanded_retry = 0.0
        # Per lane, where the next own-pending scan resumes (see
        # __own_unheld_pending_payloads).
        self._own_scan_resume: dict[str, str] = {}
        # Per lane, the stopped owners last logged as no longer holding back
        # the stranded-record sweep, so the line is written once per change.
        self._stale_pending_logged: dict[str, frozenset[str]] = {}
        # Each connector's records in flight per index slot pool, so that
        # while another connector is waiting no one connector can hold more
        # than its share of the slots (see scheduling.slot_share).
        self._slot_share: SlotShare | None = None
        if self.fair_scheduler_config.enabled:
            room = (lambda key: fairness.buffer_room(key, self._scheduler)) if fairness and fairness.buffer_room else None
            self._scheduler = DRRScheduler(self.fair_scheduler_config, self.weight_provider, room=room)
            self._slot_share = (fairness.planner if fairness and fairness.planner else SlotShare)(  # type: ignore[assignment]
                self.fair_scheduler_config.entity_depth, self.weight_provider
            )


    @override
    async def initialize(self) -> None:
        try:
            self._start_worker_thread()

            if not self.worker_loop_ready.wait(timeout=60.0):
                raise RuntimeError("Worker thread event loop not initialized in time")

            if not self.worker_loop or not self.worker_loop.is_running():
                raise RuntimeError("Worker thread event loop failed to start")

            self.redis = self._provider.create_client(
                ClientOptions(
                    decode_responses=True,
                    blocking=True,
                    # One connection is parked in XREADGROUP BLOCK for up to
                    # `block_ms` at a time; XACK/XAUTOCLAIM run on the same
                    # client and must not queue behind it. Sized off the same
                    # knob the lease/retry pools use rather than ClientOptions'
                    # conservative default.
                    max_connections=messaging_env.concurrency_redis_max_connections,
                )
            )
            await self.redis.ping()

            await self.__adopt_existing_lane_streams()
            await self.__record_lane_count()

            for topic in self.config.topics:
                try:
                    await self.redis.xgroup_create(  # type: ignore
                        topic,
                        self.config.group_id,
                        id="0",
                        mkstream=True,
                    )
                    self.logger.info(
                        "Created consumer group %s for stream %s",
                        self.config.group_id,
                        topic,
                    )
                except Exception as e:
                    if _BUSYGROUP_ERROR in str(e):
                        self.logger.debug(
                            "Consumer group %s already exists for %s",
                            self.config.group_id,
                            topic,
                        )
                    else:
                        raise

            self.logger.info(
                "Successfully initialized Redis Streams consumer for indexing"
            )
        except Exception as e:
            self.logger.error("Failed to create consumer: %s", error_text(e))
            await self.stop()
            raise

    async def __record_lane_count(self) -> None:
        """Tell producers how many lanes this consumer reads, in the lane map's
        meta hash, so a producer whose own setting differs still places
        connectors on lanes that are read.

        Best-effort: a producer without it uses its own configured count.
        """
        if self.redis is None:
            return
        lane_count = messaging_env.fair_scheduling_lane_count
        if lane_count <= 1:
            return
        for topic in messaging_env.fair_scheduling_laned_topics:
            if topic not in self.config.topics:
                continue
            try:
                await write_lane_count(self.redis, topic, lane_count)
            except Exception as e:
                self.logger.warning(
                    "Could not record the lane count for %s; producers use "
                    "their own setting: %s",
                    topic,
                    error_text(e),
                )

    def __lane_count(self, topic: str) -> int:
        """The lanes ``topic`` has: the lane map's count once read, the configured count before that."""
        return max(self._lane_counts.get(topic, 0), messaging_env.fair_scheduling_lane_count)

    async def __read_new_lanes(self, *, now_or_never: bool = False) -> None:
        """Read the lanes producers have added since: a lane is given to an org on its connector's first event, past
        the configured count, and its stream is read from its first entry. Every replica reads it, whatever lanes it was
        configured with (``INDEXING_CONSUME_LANES``); the consumer group splits the entries. ``now_or_never``: look now,
        whenever the last look was (the backlog read, which must not judge a lane it has not heard of as caught up)."""
        now = time.monotonic()
        if self.redis is None or (not now_or_never and now - self._new_lanes_checked < _NEW_LANES_INTERVAL_SECONDS):
            return
        self._new_lanes_checked = now
        for topic in messaging_env.fair_scheduling_laned_topics:
            if topic not in self.config.topics and not any(t.startswith(f"{topic}.") for t in self.config.topics):
                continue
            try:
                raw = await self.redis.hget(lane_meta_key(topic), "laneCount")  # type: ignore[misc]
                count = int(raw) if raw else 0
                if count <= self.__lane_count(topic):
                    self._lane_counts[topic] = max(count, self._lane_counts.get(topic, 0))
                    continue
                known = set(self.config.topics)
                # From the configured count up: the lanes below it are this replica's from the start, or another's.
                start = messaging_env.fair_scheduling_lane_count
                added = [f"{topic}.{n}" for n in range(start, count) if f"{topic}.{n}" not in known]
                await self.__ensure_groups(added)
            except Exception as e:
                self.logger.warning("Could not read the lane count of %s; new lanes are read later: %s", topic, type(e).__name__)
                continue
            self._lane_counts[topic] = count
            # Another look may have added some of them while this one waited on the groups (the backlog read looks at once).
            known = set(self.config.topics)
            added = [lane for lane in added if lane not in known]
            if added:
                self.config.topics = [*self.config.topics, *added]
                self.logger.info("Reading %d new lane(s) of %s, now %d lanes", len(added), topic, count)

    async def __adopt_existing_lane_streams(self) -> None:
        """Subscribe to lane streams that exist but are not configured.

        Lane count is a deployment setting, and lowering it would otherwise
        silently orphan whatever is still sitting in the lanes that dropped
        out of the configured range -- not lost, but unread until someone
        raises the count again. Discovering the lanes that actually exist
        makes the consumer drain them regardless, so reducing the lane count
        is safe without a manual drain step first.

        Best-effort: a scan failure just leaves the configured subscription
        as-is rather than blocking startup.
        """
        if self.redis is None:
            return
        bases = [
            topic for topic in self.config.topics if not _LANE_SUFFIX.search(topic)
        ]
        if not bases:
            return

        known = set(self.config.topics)
        # A replica reading a lane subset leaves the configured lanes it was
        # not given to the replicas that were; only lanes left over from a
        # larger lane count are everyone's to drain.
        subset = messaging_env.indexing_consume_lanes is not None
        subset_base = Topic.RECORD_EVENTS.value
        lane_count = messaging_env.fair_scheduling_lane_count
        discovered: list[str] = []
        try:
            for base in bases:
                async for key in self.redis.scan_iter(match=f"{base}.*"):
                    name = key.decode() if isinstance(key, bytes) else str(key)
                    suffix = _LANE_SUFFIX.search(name)
                    if name in known or not suffix:
                        continue
                    if subset and base == subset_base and int(suffix.group()[1:]) < lane_count:
                        continue
                    if await self.redis.type(name) != _STREAM_TYPE:  # type: ignore
                        continue
                    known.add(name)
                    discovered.append(name)
        except Exception as e:
            self.logger.warning(
                "Could not scan for existing lane streams; consuming only the "
                "configured ones: %s",
                error_text(e),
            )
            return

        if discovered:
            self.config.topics = [*self.config.topics, *sorted(discovered)]
            self.logger.info(
                "Adopted %d lane stream(s) that exist but are not in the "
                "configured lane range, so they drain rather than stranding: %s",
                len(discovered),
                ", ".join(sorted(discovered)),
            )

    def _on_worker_loop_started(self, loop: asyncio.AbstractEventLoop) -> None:
        """Set up this consumer's admission and lease renewal on its worker loop."""
        # A lock belongs to the loop that first waits on it, and a consumer
        # started again runs on a new loop.
        self._suspects = asyncio.Lock()
        if self.governor is not None:
            # One gate per pool, process-wide (ResourceGovernor.gate
            # memoises by pool, and raises if a second loop uses one), and
            # resolved per-message from the record's tier — index gates
            # from the event payload before admission, parse gates from
            # PipelineEventData.tier on START_PARSING. Binding them here
            # is what claims them for this loop.
            for pool in Pool:
                self.governor.gate(pool)
            self.logger.info(
                "Worker thread event loop started; using ResourceGovernor "
                "gates (index_heavy_ceiling=%d index_light_ceiling=%d "
                "heavy_parse_ceiling=%d light_parse_ceiling=%d)",
                self.governor.ceilings.index_heavy,
                self.governor.ceilings.index_light,
                self.governor.ceilings.heavy,
                self.governor.ceilings.light,
            )
        else:
            self.parsing_semaphore = asyncio.Semaphore(messaging_env.max_concurrent_parsing)
            self.indexing_semaphore = concurrency.index_semaphore(self)
            self.logger.info(
                "Worker thread event loop started with semaphores initialized"
            )
        if self.concurrency_manager is not None:
            self.lease_renewer = LeaseRenewer(
                self.logger,
                self.concurrency_manager,
                lease_seconds=messaging_env.concurrency_lease_seconds,
                interval_seconds=messaging_env.concurrency_renew_interval_seconds,
            )
            loop.call_soon(self.lease_renewer.start)

    def _take_lease_renewer(self) -> LeaseRenewer | None:
        """Detach the renewer this consumer started on the shared loop; runs on that loop."""
        renewer, self.lease_renewer = self.lease_renewer, None
        return renewer

    def _stop_taking_work(self) -> None:
        """Called on the shared loop's thread when it dies: stops reads, dispatch and PEL recovery,
        so no XAUTOCLAIM spends a delivery attempt on work no loop can run."""
        self.running = False

    def _start_worker_thread(self) -> None:
        if self._shared_worker is not None:
            self.worker_loop_ready.clear()
            loop = self._shared_worker.start()
            self.worker_loop = loop
            self._shared_worker.add_exit_listener(self._stop_taking_work)
            self._shared_worker.call(lambda: self._on_worker_loop_started(loop))
            # Reported once, under the record consumer: every consumer on the loop sees the same lag.
            self.loop_lag_monitor = self._shared_worker.lag_monitor if self.stage_admission is None and self.priority_lane is None else None
            self.worker_loop_ready.set()
            return

        def run_worker_loop() -> None:
            loop = asyncio.new_event_loop()
            with self._worker_loop_lock:
                self.worker_loop = loop
                if self._worker_stop_requested:
                    # run_forever() will return after one pass; the cleanup
                    # in its finally still runs.
                    loop.stop()
            asyncio.set_event_loop(self.worker_loop)
            self._on_worker_loop_started(self.worker_loop)
            self.loop_lag_monitor = loop_lag_monitor_from_env(self.logger, "indexing-worker")
            if self.loop_lag_monitor is not None:
                self.worker_loop.call_soon(self.loop_lag_monitor.start)
            # Set from inside the loop, not before run_forever(): initialize()
            # checks is_running() as soon as this fires.
            self.worker_loop.call_soon(self.worker_loop_ready.set)
            try:
                self.worker_loop.run_forever()
            finally:
                if self.loop_lag_monitor is not None:
                    self.loop_lag_monitor.stop()
                pending = asyncio.all_tasks(self.worker_loop)
                for task in pending:
                    task.cancel()
                if pending:
                    self.worker_loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                # Dropped with the loop it was bound to: a restart builds a
                # new renewer on the new loop, and leaving this pointing at
                # one whose task is cancelled and whose loop is closed would
                # let a lease set attach to it and silently never renew.
                self.lease_renewer = None
                self.worker_loop.close()
                self.logger.info("Worker thread event loop closed")

        self.worker_loop_ready.clear()
        self._worker_stop_requested = False
        self.worker_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="indexing-worker"
        )
        self.worker_executor.submit(run_worker_loop)

    @override
    async def cleanup(self) -> None:
        try:
            await self.stop()
        except Exception as e:
            self.logger.error("Error during cleanup: %s", error_text(e))

    async def start(  # type: ignore[override]
        self,
        message_handler: IndexingMessageHandler,
    ) -> None:
        try:
            self.running = True
            self.message_handler = message_handler
            self.main_loop = asyncio.get_running_loop()
            self._finished = asyncio.Event()
            # An episode a previous run left open must not hide this run's first WARNING.
            self._backpressure_episode.reset()

            if not self.redis:
                await self.initialize()
            register = getattr(self.governor, "add_waiting_source", None)
            if callable(register):
                register(self.queue_age)  # the health endpoint and the load signal read the oldest queued event's age

            self.consume_task = spawn_detached(self._consume_loop())
            if self.config.retention_mode == "after_ack":
                self._retention_task = spawn_detached(self.__run_retention())
            self.logger.info(
                "Started Redis Streams consumer task with parsing_ceiling=%d, "
                "light_parsing_ceiling=%d, indexing_ceiling=%d",
                concurrency.parse_ceiling(self),
                concurrency.parse_ceiling(self, ParseTier.LIGHT),
                concurrency.index_ceiling(self),
            )
        except Exception as e:
            self.logger.error("Failed to start Redis Streams consumer: %s", error_text(e))
            raise

    async def __run_retention(self) -> None:
        # Imported here: the leader lock lives with the indexing sweeps.
        from app.modules.indexing.vector_membership_backfill import (
            VectorMembershipBackfillLeaderLock,
        )

        lock = VectorMembershipBackfillLeaderLock(
            self.logger, self.config, f"stream-retention:{uuid.uuid4().hex}",
            ttl_seconds=int(DEFAULT_INTERVAL_SECONDS) * 3, key=LEADER_KEY,
        )
        try:
            await run_retention_loop(
                StreamRetention(self.redis, self.logger, lock, no_group_maxlen=self.config.max_len),  # type: ignore[arg-type]
                self.__retained_streams,
                max_age_ms=self._stream_ages or external_streams(),
            )
        finally:
            await lock.release()
            await lock.close()

    async def __retained_streams(self) -> list[str]:
        """The configured streams, every lane this consumer reads, and every lane an org has opened: the leader may be
        a consumer (priority, a stage) that does not read the record lanes, and it must trim them all the same."""
        streams = [*retained_streams(), *self.config.topics]
        for topic in messaging_env.fair_scheduling_laned_topics:
            try:
                raw = await self.redis.hget(lane_meta_key(topic), "laneCount")  # type: ignore[union-attr,misc]
            except Exception as e:
                self.logger.warning("Could not read the lane count of %s for retention: %s", topic, type(e).__name__)
                continue
            streams += [f"{topic}.{n}" for n in range(messaging_env.fair_scheduling_lane_count, int(raw or 0))]
        return list(dict.fromkeys(streams))

    async def stop(  # type: ignore[override]
        self,
        message_handler: IndexingMessageHandler | None = None,
    ) -> None:
        self.logger.info("Stopping Redis Streams consumer...")
        self.running = False
        self._unwatch_lease_wait()

        if self._retention_task:
            self._retention_task.cancel()
            self._retention_task = None
        if self.consume_task:
            self.consume_task.cancel()
            try:
                await self.consume_task
            except asyncio.CancelledError:
                self.logger.debug("Consume task cancelled")

        # Wait for in-flight tasks in a thread executor so the main event loop
        # stays responsive. Worker tasks schedule xack back onto this loop via
        # run_coroutine_threadsafe; blocking the loop here deadlocks those calls
        # and leaves messages stuck in the PEL.
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(None, self._stop_worker_thread)
        except Exception as exc:
            self.logger.error("Error stopping worker thread: %s", error_text(exc))

        self._deferred_entries.clear()
        self._held_entries.clear()
        if self._scheduler is not None:
            drained = self._scheduler.drain_all()
            if drained:
                self.logger.info(
                    "Discarded %d buffered message(s) from the fair-scheduling "
                    "queue at shutdown (left un-acked; redelivered on restart)",
                    len(drained),
                )

        if self.redis:
            try:
                await self._cleanup_empty_consumers(include_current=True)
                redis = self.redis
                self.redis = None
                await redis.aclose()
                self.logger.info("Redis Streams consumer stopped")
            except Exception as e:
                self.logger.error("Error stopping Redis Streams consumer: %s", error_text(e))

        # concurrency_manager/retry_manager are injected, not owned — closing
        # them here would break a restart (start() -> stop() -> start() reuses
        # the same instances) and duplicate indexing_main's own cleanup of
        # them. The creator (start_kafka_consumers/stop_kafka_consumers) is
        # responsible for their lifecycle.

    @override
    def is_running(self) -> bool:
        return self.running

    @override
    async def lane_backlog(self, topic: str) -> LaneBacklog:
        return await self._run_on_main_loop(self._read_lane_backlog(topic))

    async def _read_lane_backlog(self, topic: str) -> LaneBacklog:
        if self.redis is None:
            raise RuntimeError("Redis Streams consumer is not connected")
        # The lanes producers have opened up to now: one not yet read here would hold an event this view takes as caught up.
        await self.__read_new_lanes(now_or_never=True)
        streams = [
            stream
            for stream in self.config.topics
            if stream == topic
            or (stream.startswith(f"{topic}.") and _LANE_SUFFIX.search(stream))
        ]
        if not streams:
            raise RuntimeError(f"This consumer does not read {topic}")
        if messaging_env.indexing_consume_lanes is not None and topic == Topic.RECORD_EVENTS.value:
            # Reading a lane subset, this replica still judges every lane: the sweep
            # and lane upkeep take a lane missing from this reading as caught up.
            every_lane = RedisLaneRouter(self.__lane_count(topic)).lane_topics(topic)
            judged = [s for s in every_lane if s not in streams]
            await self.__ensure_groups(judged)
            streams = [*streams, *judged]
        detail = await read_stream_backlog_detail(
            self.redis, self.config.group_id, streams, self.__pending_bounds()
        )
        self.__log_stale_pending(detail.stale)

        # The same settings the lane-aware producer routes by.
        laned = topic in messaging_env.fair_scheduling_laned_topics
        lane_count = self.__lane_count(topic) if laned and messaging_env.fair_scheduling_lane_count > 1 else 1
        key_field = messaging_env.fair_scheduling_lane_key_field
        # Read whatever the producers' switch says: after a rollback to
        # hashing, assigned lanes still hold events until they drain.
        assignments = await self.__read_lane_map(topic) if lane_count > 1 else {}

        def lanes_for_event(payload: Mapping[str, object]) -> set[str]:
            key = payload.get(key_field)
            return redis_lanes_for_key(
                topic,
                None if key in (None, "") else str(key),
                streams,
                lane_count,
                assignments,
                messaging_env.fair_scheduling_lane_count,
            )

        return LaneBacklog(
            topic,
            detail.oldest_ms,
            lanes_for_event,
            detail.pending,
            oldest_pending_ms=detail.oldest_pending_ms,
            oldest_live_ms=detail.oldest_live_ms,
            stale=detail.stale,
        )

    def stopped_consumer_after_ms(self) -> int:
        """How long a consumer, and what it holds, may go untouched before it
        counts as stopped. Never under a minute: a live consumer's own loop can
        pause for seconds (a slow import, a long synchronous step) without
        refreshing anything."""
        if self.config.stopped_consumer_after_ms is not None:
            return self.config.stopped_consumer_after_ms
        return max(
            self.config.claim_min_idle_ms * _STOPPED_CONSUMER_CLAIM_WINDOWS,
            _STOPPED_CONSUMER_MIN_MS,
        )

    def __pending_bounds(self) -> PendingBounds:
        max_age_seconds = messaging_env.stranded_record_pending_max_age_seconds
        return PendingBounds(
            stale_owner_after_ms=self.stopped_consumer_after_ms(),
            max_age_ms=int(max_age_seconds * 1000) if max_age_seconds > 0 else None,
        )

    def __log_stale_pending(self, stale: "Mapping[str, StalePending]") -> None:
        for stream in [s for s in self._stale_pending_logged if s not in stale]:
            del self._stale_pending_logged[stream]
        for stream, entry in stale.items():
            owners = frozenset(entry.owners)
            if self._stale_pending_logged.get(stream) == owners:
                continue
            self._stale_pending_logged[stream] = owners
            held = ", ".join(
                f"{name} ({count} pending, silent {idle_ms / 1000:.0f}s)"
                for name, (count, idle_ms) in sorted(entry.owners.items())
            )
            self.logger.warning(
                "Queue lane %s: pending entries from %.1fh ago no longer hold back "
                "the stranded-record sweep (%s); they are reclaimed by a live consumer",
                stream,
                max(0.0, time.time() * 1000 - entry.oldest_ms) / 3_600_000,
                held or "older than the pending age cap",
            )

    async def __ensure_groups(self, streams: list[str]) -> None:
        """Create the group, from the start, on lanes another pool consumes, so
        their backlog can be read before that pool has started: a lane that
        cannot be read fails the whole reading. The pool's replicas then join
        this group, as they would one they made. Made on every read, not once,
        so a group deleted by hand comes back instead of failing the reading."""
        for stream in streams:
            try:
                await self.redis.xgroup_create(  # type: ignore[union-attr]
                    stream, self.config.group_id, id="0", mkstream=True
                )
            except Exception as e:
                if _BUSYGROUP_ERROR not in str(e):
                    raise

    async def __read_lane_map(self, topic: str) -> "Mapping[str, LaneEntry] | None":
        """The lane map, once per backlog read; None if it cannot be read,
        which makes every lane one a record's event could be on."""
        try:
            return await read_lane_map(self.redis, topic)  # type: ignore[arg-type]
        except Exception as e:
            self.logger.warning(
                "Could not read the lane map for %s, so every lane counts as "
                "one a waiting record's event could be on: %s: %s",
                topic,
                type(e).__name__,
                e,
            )
            return None

    def _stop_worker_thread(self) -> None:
        self._wait_for_active_futures()
        if self._shared_worker is not None:
            # The loop is shared: release only what this consumer started on it.
            self._shared_worker.remove_exit_listener(self._stop_taking_work)
            if self.worker_loop is not None and self.worker_loop.is_running():
                renewer = self._shared_worker.call(self._take_lease_renewer)
                if renewer is not None:
                    # Awaited, not scheduled: the resources it renews through close, and a restart
                    # starts a new renewer, only once this one has stopped.
                    try:
                        self._shared_worker.run(renewer.stop(), timeout=LeaseRenewer.STOP_TIMEOUT_S)
                    except TimeoutError:
                        self.logger.warning(
                            "Lease renewer did not stop within %.0fs", LeaseRenewer.STOP_TIMEOUT_S
                        )
            self.worker_loop = None
        else:
            with self._worker_loop_lock:
                self._worker_stop_requested = True
                loop = self.worker_loop
            # Requested even when the loop is not running yet: a stop queued before
            # run_forever() makes it return straight away, whereas skipping it
            # would leave the shutdown below waiting on a loop that never ends.
            if loop is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except RuntimeError:
                    # Closed by the worker between the check and the call.
                    self.logger.debug("Worker thread event loop already closed")
        if self.worker_executor:
            self.worker_executor.shutdown(wait=True)
            self.worker_executor = None
            self.worker_loop = None
        with self._futures_lock:
            self._active_futures.clear()
        # After the loop is gone no token can admit or release, so any count
        # left is a phantom that would throttle the next start().
        self.gate_waiters.reset()
        with self._in_flight_lock:
            self._in_flight_message_ids.clear()
            self._in_flight_record_ids.clear()
            self._record_waits.clear()
            self._record_waiters.clear()
            platform_events.emit("indexing.consumer.stopped", broker="redis", consumer_id=self._waits_consumer_id)

    def _wait_for_active_futures(self) -> None:
        """Wait for all active futures to complete, bounded by ONE shared timeout.

        Uses concurrent.futures.wait() rather than looping over futures and
        giving each up to shutdown_task_timeout individually — a sequential
        per-future timeout would let N stuck futures (e.g. messages mid
        retry-backoff during an outage, see __delay_if_retry_not_ready) stall
        shutdown for up to N * shutdown_task_timeout instead of a single
        shutdown_task_timeout window.
        """
        with self._futures_lock:
            futures_to_wait = list(self._active_futures)
        if not futures_to_wait:
            return

        self.logger.info(
            "Waiting for %d active tasks to complete (timeout: %ss total)",
            len(futures_to_wait),
            messaging_env.shutdown_task_timeout,
        )

        done, not_done = futures_wait(futures_to_wait, timeout=messaging_env.shutdown_task_timeout)

        for future in done:
            try:
                future.result()
            except Exception as e:
                self.logger.warning("Task errored during shutdown: %s", error_text(e))

        # Expected on a planned stop: release() cancels the task and its entry is redelivered. Without a running
        # loop release() cannot do that and says nothing, so this line is the only sign.
        loop = self.worker_loop
        level = logging.INFO if loop is not None and loop.is_running() else logging.WARNING
        for _ in not_done:
            self.logger.log(level, "Task timed out during shutdown")
        self._record_tasks.release(loop, not_done, self.logger)

    def _get_active_task_count(self) -> int:
        with self._futures_lock:
            return len(self._active_futures)

    def _get_gate_waiter_count(self, tier: ParseTier | None = None) -> int:
        return concurrency.get_gate_waiter_count(self, tier)

    def _heavy_gate_waiters(self) -> int:
        """Tasks spawned but not yet admitted that will take an ``INDEX_HEAVY`` permit: heavy-format work waits under
        ``ParseTier.HEAVY``, or under its cost class with ``PARSE_ADMISSION=classes`` (every class routes to the heavy
        pool, see ``effective_index_tier``). A task a priority lane keeps counted after ``admit()`` (retained) already
        holds its permit, so it is in the gate's ``in_use`` and not counted here."""
        counts, retained = self.gate_waiters.view()
        return sum(counts.get(level, 0) - retained.get(level, 0) for level in (ParseTier.HEAVY, *CostClass))

    def _dispatch_budget(self) -> concurrency.DispatchBudget:
        """Room to spawn tasks this turn. Per tier only with a scheduler:
        the broker-order path cannot pass over a record to reach another
        tier's, so a tier ceiling there would just stall the stream head."""
        return concurrency.dispatch_budget(self, tiered=self._scheduler is not None)

    def _dispatch_tier_name(self, message: StreamMessage) -> str:
        return concurrency.dispatch_tier(self, message).value

    def dispatch_stats(self) -> dict[str, Any]:
        """Dispatch admission state for the health endpoint."""
        return self._dispatch_budget().as_dict()

    def read_paused_for_admission(self) -> bool:
        """Whether reads are paused because no record could be admitted (not a downstream pause)."""
        return self._backpressure_active

    def downstream_read_pause(self) -> float:
        """Seconds every read must still wait out a downstream 429 (see ``consumer_concurrency.downstream_read_pause``)."""
        return concurrency.downstream_read_pause(self, scoped=self._scheduler is not None)

    def admission_explain(self) -> dict[str, Any]:
        """Why this consumer is or is not admitting records (see consumer_concurrency)."""
        return concurrency.admission_explain(self)

    def _slot_pool_of(self, key: FairnessKey) -> str:
        return concurrency.slot_pool_of_key(
            self, key, tier_level=self.fair_scheduler_config.tier_level
        )

    def _slot_share_plan(
        self, can_dispatch: "Callable[[Any], bool] | None" = None
    ) -> SlotSharePlan | None:
        """Each waiting connector's cap on records in flight, for one
        dispatch decision. None when fair scheduling is off.

        A connector counts as waiting in two cases. Its next buffered record
        could be dispatched now (``can_dispatch`` is the dispatch phase's own
        check): one with only records waiting out a retry backoff cannot take a
        slot, so it must not shrink anyone else's share. Or it has a
        dispatched record that has not reached the gate yet (``started`` but
        not ``admitted``, counted by ``SlotShare.plan``): that record holds
        no earlier place in the gate's arrival order, so without counting it
        another connector would get no cap and fill the gate ahead of it."""
        scheduler = self._scheduler
        slot_share = self._slot_share
        if scheduler is None or slot_share is None:
            return None
        return slot_share.plan(
            scheduler.backlogged_keys(can_dispatch),
            self._slot_pool_of,
            lambda pool: concurrency.slot_pool_limit(self, pool),
        )

    def _is_in_flight(self, message_id: str, stream_name: str | None = None) -> bool:
        """Whether this entry is being processed. Without a stream, whether
        an entry with this id is, on any stream."""
        with self._in_flight_lock:
            if stream_name is not None:
                return (stream_name, message_id) in self._in_flight_message_ids
            return any(mid == message_id for _s, mid in self._in_flight_message_ids)

    def _mark_in_flight(self, message_id: str, stream_name: str | None = None) -> None:
        with self._in_flight_lock:
            self._in_flight_message_ids.add((stream_name or "", message_id))

    def _unmark_in_flight(self, message_id: str, stream_name: str | None = None) -> None:
        with self._in_flight_lock:
            self._in_flight_message_ids.discard((stream_name or "", message_id))

    def _in_flight_by_stream(self) -> dict[str, list[str]]:
        """In-flight entry ids per stream (entries with no known stream left out)."""
        with self._in_flight_lock:
            by_stream: dict[str, list[str]] = {}
            for stream, message_id in self._in_flight_message_ids:
                if stream:
                    by_stream.setdefault(stream, []).append(message_id)
            return by_stream

    def _in_flight_count_by_stream(self) -> dict[str, int]:
        return {stream: len(ids) for stream, ids in self._in_flight_by_stream().items()}

    def _claim_record(self, record_id: str) -> bool:
        """Take this process's claim on a record, or report it already taken.

        The distributed ``record:`` lease is the cross-replica guard, but it is
        only taken when a concurrency manager is configured. Without one there
        was nothing keyed by record at all in this consumer -- entries are
        tracked by stream id -- so two deliveries carrying the same record (the
        original, and one the stranded sweep re-published) could run at the same
        time and race each other's status writes. The Kafka consumer already
        keeps the equivalent set; this is its counterpart.
        """
        with self._in_flight_lock:
            if record_id in self._in_flight_record_ids:
                return False
            self._in_flight_record_ids.add(record_id)
        return True

    def _claim_record_or_wait(self, record_id: str, stream_name: str, message_id: str) -> bool:
        """Take this process's claim on a record, or keep the entry waiting for it.

        Returning with the entry pending but untracked, as a busy record used
        to, had read-time recovery offer it again a second later, for as long
        as the other run lasted: one long reindex re-offered the same 8
        entries 34,000 times in two hours. A waiting entry stays pending under
        this consumer, its ownership refreshed, and recovery passes it over
        until the run holding the record releases it.

        The check and the park are one step under the lock: a release landing
        between them would wake no one, and the entry would wait out the
        recheck bound for a record that was already free.
        """
        now = time.monotonic()
        key = (stream_name, message_id)
        woken: tuple[str, str] | None = None
        with self._in_flight_lock:
            busy = record_id in self._in_flight_record_ids
            oldest = self.__oldest_waiter_locked(record_id) if not busy else None
            # A newer event for the record (read fresh, or a lease wait come
            # due) must not overtake the older ones waiting for it.
            behind_older = oldest is not None and oldest != key and (
                _entry_order(oldest[1]) < _entry_order(message_id)
            )
            if not busy and not behind_older:
                self._in_flight_record_ids.add(record_id)
                own = self._record_waits.get(key)
                if own is not None:
                    # Kept until its run has the lease too (_end_record_wait),
                    # so a lease wait's back-off carries across tries; meanwhile
                    # it is in flight, and counted only as that.
                    own.running = True
                    own.woken = False
                    self.__reindex_wait_locked(key, own)
                return True
            wait = self.__park_locked(stream_name, message_id, record_id, on_lease=False, now=now)
            if behind_older:
                woken = self.__wake_record_waiter_locked(record_id, now)
            waiting = self.__publish_waits_locked()
        why = (
            "older events of it are waiting; it runs after them"
            if behind_older
            else "this process is already working on it; it is offered again when that run ends"
        )
        self.__log_record_wait(wait, record_id, stream_name, message_id, waiting, why)
        if woken is not None:
            self.logger.info(
                "Record %s is free: entry %s on %s is offered again",
                record_id, woken[1], woken[0],
            )
        return False

    def _wait_for_record_lease(
        self, record_id: str, stream_name: str, message_id: str, payload: Mapping[str, Any] | None = None
    ) -> None:
        """Keep an entry whose record lease is held by another delivery (another
        replica, a pipeline stage, a retention sweep) waiting, for a delay that
        grows each time. Offered again at once, each try would hold an index
        slot for the whole lease wait.

        ``payload`` is the entry's own: its dispatch tracking has ended by now, so the time it first queued (carried
        across hand-backs) is read from it."""
        with self._in_flight_lock:
            wait = self.__park_locked(
                stream_name, message_id, record_id, on_lease=True, now=time.monotonic(),
                enqueued_ms=self._enqueued_ms(message_id, payload or {}),
            )
            waiting = self.__publish_waits_locked()
        retry_in = f"; retried in {wait.due_at - wait.parked_at:.0f}s" if wait is not None else ""
        self.__log_record_wait(
            wait, record_id, stream_name, message_id, waiting,
            f"its lease is held by another delivery{retry_in}",
        )

    def __publish_waits_locked(self) -> int:
        """Publish this consumer's wait count; hold _in_flight_lock.

        Under the lock that changes the waits, so counts are published in the
        order the changes happened: published after it, a worker's older count
        could land after the main loop's newer one and stay. The gauge is the
        total over every consumer in the process (the record and priority
        consumers both wait), not whichever published last.
        """
        waiting = len(self._record_waits)
        platform_events.emit("indexing.record_waits.changed", broker="redis", consumer_id=self._waits_consumer_id, waiting=waiting)
        return waiting

    def __park_locked(
        self, stream_name: str, message_id: str, record_id: str, *, on_lease: bool, now: float,
        enqueued_ms: float | None = None,
    ) -> _RecordWait | None:
        """Add or renew an entry's wait; None when the list is full. Hold _in_flight_lock."""
        key = (stream_name, message_id)
        wait = self._record_waits.get(key)
        if wait is None:
            if len(self._record_waits) >= _RECORD_WAIT_LIMIT:
                return None
            wait = _RecordWait(
                record_id, on_lease, now, now, parks=0,
                enqueued_ms=enqueued_ms or self._dispatched.get(key) or self._enqueued_ms(message_id, {}),
            )
            self._record_waits[key] = wait
        elif wait.record_key != record_id:
            self.__unindex_wait_locked(key, wait)
        wait.parks = wait.parks + 1 if wait.on_lease == on_lease else 1
        wait.record_key = record_id
        wait.on_lease = on_lease
        wait.parked_at = now
        wait.woken = False
        wait.running = False
        self.__reindex_wait_locked(key, wait)
        if on_lease:
            wait.lease_losses += 1
            # The exponent is capped before the power: a float times 2**1024
            # raises OverflowError before min() can cap the product.
            exponent = min(wait.lease_losses - 1, _RECORD_LEASE_BACKOFF_MAX_EXPONENT)
            delay = min(
                messaging_env.record_lease_wait_seconds * 2 ** exponent,
                _RECORD_LEASE_RETRY_MAX_SECONDS,
            )
        else:
            delay = _RECORD_WAIT_RECHECK_SECONDS
        wait.due_at = now + delay
        return wait

    def __log_record_wait(
        self,
        wait: _RecordWait | None,
        record_id: str,
        stream_name: str,
        message_id: str,
        waiting: int,
        why: str,
    ) -> None:
        if wait is None:
            now = time.monotonic()
            if now - self._record_wait_limit_logged_at >= _RECORD_WAIT_LIMIT_LOG_EVERY_SECONDS:
                self._record_wait_limit_logged_at = now
                self.logger.warning(
                    "Entry %s on %s cannot wait for record %s (%s): %d entries already "
                    "wait for their records. Left pending; recovery offers it again",
                    message_id, stream_name, record_id, why, waiting,
                )
            return
        # Once per wait at INFO: a re-park after the recheck bound, while a
        # long run still holds the record, is expected and would repeat.
        self.logger.log(
            logging.INFO if wait.parks == 1 else logging.DEBUG,
            "Entry %s on %s waits for record %s: %s (wait %d, %d entries waiting)",
            message_id, stream_name, record_id, why, wait.parks, waiting,
        )

    @staticmethod
    def __local_entry(key: tuple[str, str]) -> tuple[tuple[int, ...], str, tuple[str, str]]:
        return (_entry_order(key[1]), key[0], key)

    def __unindex_wait_locked(self, key: tuple[str, str], wait: _RecordWait) -> None:
        waiters = self._record_waiters.get(wait.record_key)
        if waiters is None:
            return
        waiters.keys.discard(key)
        waiters.active.discard(key)
        entry = self.__local_entry(key)
        for ordered in (waiters.local, waiters.lease):
            at = bisect.bisect_left(ordered, entry)
            if at < len(ordered) and ordered[at] == entry:
                del ordered[at]
        if not waiters.keys:
            del self._record_waiters[wait.record_key]

    def __reindex_wait_locked(self, key: tuple[str, str], wait: _RecordWait) -> None:
        """Bring the record's state in line with this wait's flags; call after
        changing any of them. Hold _in_flight_lock."""
        self.__unindex_wait_locked(key, wait)
        waiters = self._record_waiters.setdefault(wait.record_key, _RecordWaiters())
        waiters.keys.add(key)
        if not wait.on_lease:
            bisect.insort(waiters.local, self.__local_entry(key))
        elif not wait.running:
            bisect.insort(waiters.lease, self.__local_entry(key))
        if wait.woken or wait.running:
            waiters.active.add(key)

    def __drop_wait_locked(self, key: tuple[str, str]) -> _RecordWait | None:
        wait = self._record_waits.pop(key, None)
        if wait is not None:
            self.__unindex_wait_locked(key, wait)
        return wait

    def _end_record_wait(self, stream_name: str, message_id: str) -> None:
        with self._in_flight_lock:
            if self.__drop_wait_locked((stream_name, message_id)) is None:
                return
            self.__publish_waits_locked()

    def __oldest_local_waiter_locked(self, record_id: str) -> tuple[str, str] | None:
        waiters = self._record_waiters.get(record_id)
        return waiters.local[0][2] if waiters is not None and waiters.local else None

    def __oldest_waiter_locked(self, record_id: str) -> tuple[str, str] | None:
        """The record's oldest waiting entry, lease waits included: a newer
        event must not run ahead of an older one only because that one waits
        on a lease held elsewhere. A running lease wait is in flight and
        holds the record, so it is not counted."""
        waiters = self._record_waiters.get(record_id)
        if waiters is None:
            return None
        heads = [ordered[0] for ordered in (waiters.local, waiters.lease) if ordered]
        return min(heads)[2] if heads else None

    def __older_lease_wait_locked(self, record_id: str, key: tuple[str, str]) -> bool:
        """Whether an entry of the record older than ``key`` waits on a lease
        held elsewhere. Until it resolves (runs, or is let go), a newer local
        waiter is neither woken nor due: offered, it would only find the older
        one and park again, once per recovery pass for the older one's whole
        delay."""
        waiters = self._record_waiters.get(record_id)
        return (
            waiters is not None
            and bool(waiters.lease)
            and waiters.lease[0][:2] < self.__local_entry(key)[:2]
        )

    def __has_active_waiter_locked(self, record_id: str) -> bool:
        waiters = self._record_waiters.get(record_id)
        return waiters is not None and bool(waiters.active)

    def __wake_record_waiter_locked(self, record_id: str, now: float) -> tuple[str, str] | None:
        """Wake the oldest entry waiting for this process's run of a record.

        One at a time: the first to run takes the record again, so waking the
        rest only sends them back to wait, and a record with many queued
        events would cost a wasted delivery per waiter per run. Nothing is
        woken while the record is held, or while a waiter is already woken or
        running (it is on its way). Hold _in_flight_lock.
        """
        if record_id in self._in_flight_record_ids or self.__has_active_waiter_locked(record_id):
            return None
        key = self.__oldest_local_waiter_locked(record_id)
        if key is None or self.__older_lease_wait_locked(record_id, key):
            return None
        wait = self._record_waits[key]
        wait.woken = True
        wait.due_at = now
        self.__reindex_wait_locked(key, wait)
        return key

    def __wake_and_log(self, record_ids: set[str]) -> None:
        now = time.monotonic()
        with self._in_flight_lock:
            woken = [(r, self.__wake_record_waiter_locked(r, now)) for r in record_ids]
        for record_id, key in woken:
            if key is not None:
                self.logger.info(
                    "Record %s is free: entry %s on %s is offered again",
                    record_id, key[1], key[0],
                )

    def __wait_is_due_locked(
        self, key: tuple[str, str], wait: _RecordWait, now: float
    ) -> bool:
        """Whether recovery may offer a waiting entry again. Hold _in_flight_lock.

        A running wait is in flight, and is counted as that. A lease wait is
        due when its delay is up. A wait on this process's own run never is
        while the record is still held here: a record still held has not been
        released, and re-offered on its recheck bound instead, each waiter of
        a two-hour reindex would be dispatched every minute only to wait
        again. Once the record is free, only one waiter is ever due, the
        woken one; without one (a release that reached no waiter), the oldest
        once its recheck bound is up. Every waiter whose bound passed during
        a long run would otherwise be due at once, offered in whatever order
        recovery's scan met them.
        """
        if wait.running:
            return False
        if wait.record_key in self._in_flight_record_ids:
            # A lease wait too: offered now, it would only wait on the
            # sibling, then try the lease again from the start.
            return False
        if wait.on_lease:
            return wait.due_at <= now
        if self.__older_lease_wait_locked(wait.record_key, key):
            return False
        if wait.woken:
            return True
        if wait.due_at > now or self.__has_active_waiter_locked(wait.record_key):
            return False
        return self.__oldest_local_waiter_locked(wait.record_key) == key

    def _is_waiting_for_record(self, message_id: str, stream_name: str | None = None) -> bool:
        """Whether an entry is waiting for its record and not due yet (a
        running wait is in flight, which the caller sees separately)."""
        if not self._record_waits:
            return False
        now = time.monotonic()
        with self._in_flight_lock:
            if stream_name is not None:
                key = (stream_name, message_id)
                wait = self._record_waits.get(key)
                return wait is not None and not wait.running and not self.__wait_is_due_locked(key, wait, now)
            return any(
                key[1] == message_id and not wait.running and not self.__wait_is_due_locked(key, wait, now)
                for key, wait in self._record_waits.items()
            )

    async def __tracked_ids_may_be_stale(self, topic: str, now: float) -> bool:
        """Whether this consumer's pending list on ``topic`` holds an entry it
        does not track, checked against the actual ids (``__has_unheld_pending``,
        paged and read-only). At most once per ownership refresh interval per
        lane: a stale id lasts only until the next refresh forgets it."""
        last = self._tracked_checked_at.get(topic, 0.0)
        if now - last < self.__ownership_refresh_interval():
            return False
        self._tracked_checked_at[topic] = now
        return await self.__has_unheld_pending(topic)

    def _tracked_ids_by_stream(self) -> dict[str, set[str]]:
        """In-flight entries and those still waiting, by stream, from one
        snapshot: taken apart, an entry moving between the two in between
        would be counted in both."""
        now = time.monotonic()
        with self._in_flight_lock:
            tracked: dict[str, set[str]] = {}
            for stream, message_id in self._in_flight_message_ids:
                if stream:
                    tracked.setdefault(stream, set()).add(message_id)
            for key, wait in self._record_waits.items():
                if not wait.running and not self.__wait_is_due_locked(key, wait, now):
                    tracked.setdefault(key[0], set()).add(key[1])
            return tracked

    def _record_waits_by_stream(self, *, not_due_only: bool) -> dict[str, list[str]]:
        """Every waiting entry id by stream, or only those still waiting: not
        due, and not running (which the in-flight count already holds)."""
        now = time.monotonic()
        with self._in_flight_lock:
            by_stream: dict[str, list[str]] = {}
            for key, wait in self._record_waits.items():
                if not_due_only and (wait.running or self.__wait_is_due_locked(key, wait, now)):
                    continue
                by_stream.setdefault(key[0], []).append(key[1])
            return by_stream

    def __confirm_record_waits(
        self, stream_name: str, refreshed: list[str], still_ours: set[str], now: float
    ) -> None:
        """Account for one refreshed chunk of a stream's ids.

        Waits in it still pending here are confirmed by their own time, so a
        later chunk that fails does not make them look at risk. Waits in it
        that are not (acknowledged, trimmed, or claimed by a peer) are
        forgotten, and their record's next waiter is woken.
        """
        with self._in_flight_lock:
            gone: list[tuple[tuple[str, str], _RecordWait]] = []
            for message_id in refreshed:
                key = (stream_name, message_id)
                wait = self._record_waits.get(key)
                if wait is None:
                    continue
                if message_id in still_ours:
                    wait.confirmed_at = now
                else:
                    gone.append((key, wait))
            for key, _wait in gone:
                self.__drop_wait_locked(key)
            if gone:
                self.__publish_waits_locked()
        if not gone:
            return
        for (stream, message_id), wait in gone:
            self.logger.debug(
                "Entry %s on %s stopped waiting for record %s: no longer pending here",
                message_id, stream, wait.record_key,
            )
        self.__wake_and_log({wait.record_key for _key, wait in gone})

    def __release_record_waits_at_risk(self, risk_after: float, now: float) -> None:
        """Stop keeping waits whose ownership could not be confirmed, for the
        reason __sweep_stale_buffered releases held entries: a peer may be
        about to claim them. Recovery's reassert refuses an entry a peer took,
        and offers one still ours again."""
        with self._in_flight_lock:
            at_risk = [
                (key, wait)
                for key, wait in self._record_waits.items()
                if now - max(
                    wait.parked_at, wait.confirmed_at, self._ownership_confirmed_at.get(key[0], 0.0)
                ) >= risk_after
            ]
            for key, _wait in at_risk:
                self.__drop_wait_locked(key)
            if at_risk:
                self.__publish_waits_locked()
        if not at_risk:
            return
        # One let go may have been its record's woken waiter.
        self.__wake_and_log({wait.record_key for _key, wait in at_risk})
        self.logger.warning(
            "Stopped keeping %d entry(ies) waiting for their records: their "
            "ownership could not be confirmed for %.0fs; recovery offers them "
            "again if no one else takes them",
            len(at_risk),
            risk_after,
        )

    def _release_record(
        self, record_id: str, entry: tuple[str, str] | None = None
    ) -> None:
        """Release this process's claim on a record and wake its next waiter.

        ``entry`` is the run's own entry. Its wait, if it still has one, ran
        without reaching the record's lease (the consumer stopping, an error
        before admission): the entry is still pending, and as the oldest of
        its record's events it is the one offered again.
        """
        now = time.monotonic()
        with self._in_flight_lock:
            self._in_flight_record_ids.discard(record_id)
            own = self._record_waits.get(entry) if entry is not None else None
            if own is not None and own.running:
                own.running = False
                own.woken = not own.on_lease
                own.due_at = now
                self.__reindex_wait_locked(entry, own)
                woken = None
            else:
                woken = self.__wake_record_waiter_locked(record_id, now)
        if woken is not None:
            self.logger.info(
                "Record %s is free: entry %s on %s is offered again",
                record_id, woken[1], woken[0],
            )

    def _is_record_in_flight(self, record_id: str) -> bool:
        with self._in_flight_lock:
            return record_id in self._in_flight_record_ids

    @staticmethod
    def _pending_detail_id(detail: dict) -> str | None:
        raw_id = detail.get("message_id", detail.get(b"message_id"))
        if raw_id is None:
            return None
        return raw_id.decode() if isinstance(raw_id, bytes) else str(raw_id)

    async def _cleanup_empty_consumers(
        self,
        topic: str | None = None,
        *,
        include_current: bool = False,
    ) -> None:
        if self.redis is None:
            return

        topics = [topic] if topic is not None else self.config.topics
        for stream_name in topics:
            try:
                consumers = await self.redis.xinfo_consumers(  # type: ignore
                    stream_name,
                    self.config.group_id,
                )
                for consumer in consumers:
                    raw_name = consumer.get("name", consumer.get(b"name"))
                    name = (
                        raw_name.decode()
                        if isinstance(raw_name, bytes)
                        else str(raw_name)
                    )
                    if name == self.consumer_name and not include_current:
                        continue
                    pending = int(
                        consumer.get("pending", consumer.get(b"pending", 0))
                    )
                    idle_ms = int(
                        consumer.get("idle", consumer.get(b"idle", 0))
                    )
                    if pending != 0:
                        continue
                    if name != self.consumer_name:
                        if idle_ms > self.stopped_consumer_after_ms():
                            await self.__remove_if_stopped(stream_name, name)
                        continue
                    await self.redis.xgroup_delconsumer(  # type: ignore
                        stream_name,
                        self.config.group_id,
                        name,
                    )
            except Exception as exc:
                self.logger.debug(
                    "Could not clean empty Redis Stream consumers for %s: %s",
                    stream_name,
                    error_text(exc),
                )

    async def _should_dead_letter(
        self,
        topic: str,
        message_id: str,
        stable_message_id: str | None = None,
        parsed_message: StreamMessage | None = None,
    ) -> bool:
        """Check if message should be dead-lettered based on failure retry count.

        With a retry tracker, only its failure count decides here. Redis's own
        times_delivered goes up on every claim (each restart claims every
        entry the dead consumer held, buffered or not; so does a claim of an
        entry left waiting for its record's lock), so as a dead-letter rule it
        dropped healthy work. The poison loop it guarded against (#2992), a
        record that kills the process before any failure is counted, is now
        bounded by the tracker's unfinished attempts, counted in
        ``_process_message_wrapper``. Without a tracker, times_delivered is
        still the backstop.

        ``stable_message_id`` is the ``_retry_tracking_id`` a re-queued entry
        carries in its payload — RetryManager state is keyed by that stable
        id everywhere else (see ``_process_message_wrapper``), not by the
        current Redis message_id, which changes on every re-queue. Falls back
        to ``message_id`` when no stable id is available (first delivery).
        """
        max_attempts = messaging_env.max_delivery_attempts
        delivery_backstop = messaging_env.redis_max_deliveries
        tracking_id = stable_message_id or message_id

        if self.retry_manager is not None:
            try:
                failure_count = await self._get_retry_count(tracking_id)
            except Exception as e:
                self.logger.error("Error checking app-tracked retry count: %s", error_text(e))
                return False
            if failure_count >= max_attempts:
                return await self._abandon_or_leave_pending(
                    topic,
                    message_id,
                    tracking_id,
                    parsed_message,
                    reason=(
                        f"exhausted {failure_count} of {max_attempts} "
                        "allowed failures"
                    ),
                    attempts=failure_count,
                    ack=lambda: self.redis.xack(  # type: ignore[union-attr]
                        topic, self.config.group_id, message_id
                    ),
                )
            return False

        try:
            details = await self.redis.xpending_range(  # type: ignore
                topic,
                self.config.group_id,
                min=message_id,
                max=message_id,
                count=1,
            )
            times_delivered = int(details[0].get("times_delivered", 0)) if details else 0
        except Exception as e:
            self.logger.error("Error checking delivery count: %s", error_text(e))
            return False

        if times_delivered >= delivery_backstop:
            record_id = (
                concurrency.work_key(parsed_message.payload, "") if parsed_message else None
            )
            # A sibling delivery of the same record is still running in this
            # process. times_delivered here is often an own-PEL re-read, not
            # a crash loop; abandoning would ACK the entry and mark FAILED
            # under the live handler.
            if record_id and self._is_record_in_flight(str(record_id)):
                return False
            return await self._abandon_or_leave_pending(
                topic,
                message_id,
                tracking_id,
                parsed_message,
                reason=(
                    f"delivered {times_delivered} times "
                    f"(backstop {delivery_backstop}); likely crashing "
                    "the consumer before the failure counter is written"
                ),
                attempts=times_delivered,
                ack=lambda: self.redis.xack(  # type: ignore[union-attr]
                    topic, self.config.group_id, message_id
                ),
            )

        return False

    async def _abandon_or_leave_pending(
        self,
        topic: str,
        message_id: str,
        tracking_id: str,
        parsed_message: StreamMessage | None,
        *,
        reason: str,
        attempts: int,
        ack: Callable[[], Awaitable[Any]],
    ) -> bool:
        """Abandon the message; if the ack itself fails, leave it in the PEL.

        Always ``True``: the decision to abandon has been made, and the sink
        has been told. The failure mode this closes is a Redis error inside
        the ack turning into "not dead-lettered" -- the message was then
        dispatched as healthy work straight after the sink had marked its
        record abandoned. Left un-acked instead, the next drain finds it,
        re-evaluates it and acks it once Redis answers again.
        """
        try:
            await self._abandon_message(
                topic, message_id, tracking_id, parsed_message, reason=reason, attempts=attempts, ack=ack,
            )
        except Exception as e:
            self.logger.error(
                "Dead-lettering %s could not be completed (%s); leaving it pending for the next drain",
                message_id, error_text(e),
            )
        return True

    async def _abandon_message(
        self,
        topic: str,
        message_id: str,
        tracking_id: str,
        parsed_message: StreamMessage | None,
        *,
        reason: str,
        attempts: int,
        ack: Callable[[], Awaitable[Any]],
        user_reason: str | None = None,
    ) -> None:
        """Give up on a message: tell the sink, then acknowledge it.

        The notification comes first and on every path. An XACK is final — the
        entry leaves the PEL and nothing redelivers it — so a record whose
        message is dropped without this is left on whatever status it happened
        to hold, which no recovery sweep revisits, and the log names only a
        stream id that no longer resolves to anything.

        A message about anything but one record's indexing is kept between the two
        (``dead_letters``); one that cannot be kept is treated as one that could
        not be acknowledged, and stays pending.

        ``ack`` is supplied by the caller because acknowledging is loop-bound:
        the drain loop owns ``self.redis`` directly, while the processing
        wrapper runs on the worker loop and has to bridge back (see
        ``_ack_message``).
        """
        await notify_abandoned(
            self.disposition_sink,
            self.logger,
            parsed_message,
            reason=reason,
            attempts=attempts,
            user_reason=user_reason,
        )
        try:
            try:
                await dead_letters.keep_message(
                    topic, self.config.group_id, tracking_id, parsed_message, reason=reason, attempts=attempts
                )
            except Exception as e:
                raise RedisAcknowledgementError("message could not be kept") from e
            await ack()
        except Exception as e:
            # Still pending: the next delivery decides again. index.end keeps the record's own exception, so the ack's
            # is written here, in the delivery's context (the task callback that would see it runs outside it).
            if timing.note(reason="ack_failed", exc=e):
                log_failure(self.logger, "index.ack_failed", e, level=logging.WARNING, include_error_text=False)
            raise
        # In a record's run, its index.end says it.
        if not timing.note(disposition="dead_letter"):
            self.logger.warning(
                "Dead-lettered %s (%s, tracking id %s): %s",
                message_id,
                describe_message(parsed_message),
                tracking_id,
                reason,
            )
        await self._clear_retry_tracking(tracking_id)

    async def _wait_out_backpressure(self) -> None:
        """Block while a downstream service has an active 429+Retry-After
        pause signalled that holds every record, so this consumer stops pulling
        new work a saturated parser/embedder would just reject again. With the
        fair scheduler a Docling pause does not stop reads: the dispatch phase
        holds the records that call Docling (``downstream_read_pause``).

        Polls in small increments and re-checks ``self.running`` between
        them, mirroring ``_delay_if_retry_not_ready``, so shutdown interrupts
        the wait instead of blocking on it.
        """
        if self.backpressure_coordinator is None:
            return
        while self.running and (remaining := self.downstream_read_pause()) > 0.0:
            if not self._downstream_backpressure_active:
                self._downstream_backpressure_active = True
                self.logger.warning(
                    "Downstream backpressure from %s: pausing new stream "
                    "reads for %.1fs; consumer group %s",
                    ", ".join(concurrency.read_pausing_services(self, scoped=self._scheduler is not None)),
                    remaining,
                    self.config.group_id,
                )
            # Buffered entries stay un-ACKed through a pause of any length;
            # keep their ownership confirmed, or the sweep would read a long
            # pause as a failed refresh and release them.
            await self.__refresh_held_ownership()
            # Nothing is read meanwhile, so the read phase's refresh does not run: without this the age stays at its
            # value from before the pause and the high-age warning cannot fire however long the pause lasts.
            await self.__refresh_queue_age()
            remaining = self.downstream_read_pause()
            await asyncio.sleep(min(_DELAY_POLL_INTERVAL_SECONDS, remaining) if remaining > 0 else _DELAY_POLL_INTERVAL_SECONDS)
        if self._downstream_backpressure_active:
            self._downstream_backpressure_active = False
            self.logger.info(
                "Downstream backpressure cleared; resuming stream reads; consumer group %s", self.config.group_id
            )

    async def __recover_entry(
        self, topic: str, message_id: str, fields: dict[str, str], *, owned: bool
    ) -> bool:
        """Take responsibility for one pending entry recovery found.

        ``owned`` entries were found in this consumer's own pending list by
        read-only XPENDING + XRANGE, so their idle timer kept climbing and a
        peer's XAUTOCLAIM could take one before it is dispatched: ownership
        is reasserted first with ``XCLAIM JUSTID``, which resets idle time
        without counting a delivery (same as ``__refresh_held_ownership``).
        Entries from XAUTOCLAIM are already freshly claimed.

        Returns whether the entry was handed on (buffered or dispatched).
        """
        prefix = "own " if owned else ""
        if self.__already_held(message_id, topic):
            return False
        try:
            parsed_message = await self._parse_message(message_id, fields, topic)
            with log_fields(topic=topic, message_id=message_id), bound_message(parsed_message):
                stable_message_id = self._get_stable_message_id(message_id, parsed_message)
                # Before the dead-letter check, which may acknowledge the entry:
                # one a peer claimed since the scan found it is not ours to ack.
                # Reasserted, its idle time is reset, so no peer can claim it
                # in the claim window that follows.
                if owned and not await self.__reclaim_for_dispatch(topic, message_id):
                    return False
                if await self._should_dead_letter(
                    topic, message_id, stable_message_id, parsed_message
                ):
                    return False
                self.logger.info(
                    "Recovering %spending message: stream=%s, id=%s",
                    prefix,
                    topic,
                    message_id,
                )
                # An entry that waited in the pending list is checked like a fresh read: while the embedding
                # precision and the indexes disagree it goes back before anything is downloaded.
                hand_back_delay = self.__precision_delay(parsed_message)
                if hand_back_delay is not None and parsed_message is not None:
                    return await self.__hand_back_entry(topic, message_id, parsed_message, hand_back_delay)
                # Acknowledges an unparseable envelope, as a fresh read does;
                # left pending it would sit at the head of this lane's recovery
                # for good, since reclaiming never counts a delivery.
                await self.__enqueue_parsed(topic, message_id, fields, parsed_message)
                if parsed_message is None:
                    return True
                return self.__already_held(message_id, topic)
        except Exception as e:
            self.logger.error(
                "Error recovering %spending message %s: %s", prefix, message_id, error_text(e)
            )
            self.__remember_unhanded(topic, message_id)
            return False

    def __remember_unhanded(self, topic: str, message_id: str, *, gone: bool = False) -> None:
        """Keep an entry that recovery may have left pending under this consumer
        without holding it, for ``__retry_unhanded``: a faster way back than
        read-time own-pending recovery, which finds it again from the pending
        list (beside other consumers too, once a second and only with room),
        so a full list never strands it."""
        key = (topic, message_id)
        self._unhanded.pop(key, None)
        self._unacked_gone.pop(key, None)
        if len(self._unhanded) + len(self._unacked_gone) >= _UNHANDED_LIMIT:
            # Unreachable for claimed entries: every claim is bounded by
            # __retry_room. An own entry found by a pending-list scan is not
            # remembered past the bound, but nothing is evicted either, and the
            # next scan finds it again.
            self.logger.warning(
                "Not remembering pending entry %s on %s for a retry: %d already are",
                message_id, topic, len(self._unhanded) + len(self._unacked_gone),
            )
            return
        (self._unacked_gone if gone else self._unhanded)[key] = None

    def __retry_room(self) -> int:
        """Claims recovery may still make. Each claimed entry that is not handed
        on is remembered for a retry, so no path claims past the list's room
        and none is ever forgotten while pending under this consumer."""
        return max(0, _UNHANDED_LIMIT - len(self._unhanded) - len(self._unacked_gone))

    async def __retry_unhanded_when_due(self) -> None:
        """At most once a second, and before any full-buffer or backpressure
        return: an entry left without a body needs no room to be acknowledged."""
        now = time.monotonic()
        if (self._unhanded or self._unacked_gone) and now - self._last_unhanded_retry >= _RECOVERY_INTERVAL_SECONDS:
            self._last_unhanded_retry = now
            await self.__retry_unhanded()

    async def __retry_unhanded(self) -> None:
        """Retry what recovery left pending under this consumer, in two parts
        so neither waits behind the other.

        Ids whose entry is gone need only an XACK: all of them, every pass,
        whatever the buffer. Entries with a body are offered again in turn, up
        to ``_RECOVERY_BATCH`` a pass from the front of the list, each moved to
        the back as it is examined, so every one is examined within
        ceil(n / batch) passes. Each is first
        confirmed pending under this consumer (else it was acknowledged or
        taken, and is forgotten); ``__recover_entry(owned=True)`` reasserts
        ownership with ``XCLAIM JUSTID``, so no delivery is counted.
        """
        for topic, message_id in list(self._unacked_gone):
            if not self.running:
                return
            try:
                if await self.__pending_here(topic, message_id):
                    await self.redis.xack(topic, self.config.group_id, message_id)  # type: ignore[union-attr]
                del self._unacked_gone[(topic, message_id)]
            except Exception as e:
                self.logger.warning("Could not acknowledge trimmed entry %s on %s: %s", message_id, topic, error_text(e))
        for topic, message_id in list(self._unhanded)[:_RECOVERY_BATCH]:
            if not self.running:
                return
            key = (topic, message_id)
            # To the back before anything else, whatever the outcome (done,
            # failed, still waiting): no set of ids can keep the front of the
            # list and shadow the rest.
            self._unhanded.pop(key, None)
            self._unhanded[key] = None
            try:
                if self.__already_held(message_id, topic) or not await self.__pending_here(topic, message_id):
                    self._unhanded.pop(key, None)
                    continue
                found = await self.redis.xrange(topic, min=message_id, max=message_id, count=1)  # type: ignore[union-attr]
                if not found:
                    await self.redis.xack(topic, self.config.group_id, message_id)  # type: ignore[union-attr]
                    self._unhanded.pop(key, None)
                    continue
                if self._scheduler is not None and not self.__buffer_has_room():
                    continue
                if self._scheduler is None and not self.__fifo_admission_open():
                    # Without a scheduler the handoff starts the task: the same
                    # admission as the FIFO read loop applies.
                    continue
                self._unhanded.pop(key, None)
                await self.__recover_entry(topic, message_id, found[0][1], owned=True)
            except Exception as e:
                self.logger.warning("Could not retry pending entry %s on %s: %s", message_id, topic, error_text(e))

    def __fifo_admission_open(
        self,
        *,
        budget: concurrency.DispatchBudget | None = None,
        saturated: bool | None = None,
    ) -> bool:
        """Whether the FIFO path may start another task: the dispatch budget is
        not blocked and the index gates are not all in use."""
        budget = budget or self._dispatch_budget()
        if saturated is None:
            saturated = concurrency.index_gates_saturated(self)
        return not (budget.blocked or saturated)

    async def __pending_here(self, topic: str, message_id: str) -> bool:
        mine = await self.redis.xpending_range(  # type: ignore[union-attr]
            topic, self.config.group_id, min=message_id, max=message_id,
            count=1, consumername=self.consumer_name,
        )
        return bool(mine)

    async def __autoclaim(
        self, topic: str, start_id: str, count: int
    ) -> tuple[str, list[tuple[str, dict[str, str]]]]:
        """One XAUTOCLAIM page: entries idle past ``claim_min_idle_ms`` in any
        consumer's pending list -- a crashed replica's, or this one's own --
        become this consumer's. Returns the next cursor and what it claimed."""
        result = await self.redis.xautoclaim(  # type: ignore
            topic,
            self.config.group_id,
            self.consumer_name,
            min_idle_time=self.config.claim_min_idle_ms,
            start_id=start_id,
            count=count,
        )
        # Redis 7 replies (cursor, entries, deleted ids); 6.2 has no third part
        # and answers a deleted entry with an empty slot instead, which carries
        # no id: own-pending recovery acknowledges those (it finds no body).
        next_id, claimed = result[0], [
            (message_id, fields)
            for message_id, fields in result[1] or []
            if message_id is not None and fields is not None
        ]
        if claimed:
            self.logger.debug(
                "XAUTOCLAIM on %s took %d idle entry(ies)", topic, len(claimed)
            )
        if isinstance(next_id, bytes):
            next_id = next_id.decode()
        return str(next_id), list(claimed or [])

    async def _drain_pending(self) -> bool:
        """Re-process messages left in the Pending Entries List (PEL).

        Called at startup and whenever the streams go idle. Returns True if
        any pending messages were processed.

        Phase 1: XAUTOCLAIM to steal idle messages from other (crashed)
        consumers. Phase 2: recover entries already in THIS consumer's
        pending list that it is not holding.

        Both phases take the lanes in turn, a share of the budget each per
        round, instead of draining one lane until the buffer is full. A
        restart after a first sync can leave thousands of entries pending in
        one lane; taken lane by lane, the buffer filled with that lane alone
        and every other connector waited behind it.
        """
        processed_any = False
        topics = list(self.config.topics)

        # Phase 1: claim idle messages from other (possibly crashed) consumers.
        cursors: dict[str, str] = dict.fromkeys(topics, "0-0")
        # Entries an empty page stepped over, per lane. An empty page is not
        # the end of a lane: its head can be entries this consumer holds and
        # keeps fresh, with a stopped consumer's entries behind them.
        stepped: dict[str, int] = dict.fromkeys(topics, 0)
        active = list(topics)
        while active and self.running:
            # A drain can run long; keep held entries confirmed meanwhile.
            await self.__refresh_held_ownership()
            budget = self._dispatch_budget()
            if budget.blocked:
                await asyncio.sleep(0.5)
                continue
            claim_budget = self.__recovery_claim_budget(budget.remaining)
            if claim_budget <= 0:
                break
            per_lane = max(1, claim_budget // len(active))
            for topic in list(active):
                if not self.running:
                    return processed_any
                claim = min(
                    per_lane,
                    self.__recovery_claim_budget(self._dispatch_budget().remaining),
                )
                if claim <= 0:
                    break
                try:
                    next_id, claimed = await self.__autoclaim(topic, cursors[topic], claim)
                except Exception as e:
                    self.logger.error("Error during XAUTOCLAIM on %s: %s", topic, error_text(e))
                    active.remove(topic)
                    continue
                stepped[topic] = 0 if claimed else stepped[topic] + claim * _XAUTOCLAIM_SCAN_FACTOR
                moved = next_id != cursors[topic]
                cursors[topic] = next_id
                if (
                    next_id == "0-0"
                    or not moved
                    or stepped[topic] > self.__pending_scan_pages(topic) * _PENDING_SCAN_PAGE
                ):
                    active.remove(topic)
                for message_id, fields in claimed:
                    if not self.running:
                        return processed_any
                    if self._dispatch_budget().blocked:
                        break
                    if await self.__recover_entry(topic, message_id, fields, owned=False):
                        processed_any = True

        # Phase 2: recover messages already in THIS consumer's PEL.
        #
        # Skipped unless something in it is genuinely unaccounted for.
        # Must not use XREADGROUP id="0": Redis increments times_delivered
        # on every own-PEL re-read, and the dead-letter backstop treats
        # that counter as a crash loop. A healthy entry left untracked
        # (buffer full) or sitting behind a sibling delivery was being
        # failed after ~10 idle cycles (~1 min). XPENDING is read-only;
        # XRANGE fetches the payload without counting a delivery.
        lanes = [topic for topic in topics if await self.__has_unheld_pending(topic)]
        # Ids this pass has already tried, so an entry that is still pending
        # when the next round looks again is not taken twice.
        tried: set[tuple[str, str]] = set()
        while lanes and self.running:
            await self.__refresh_held_ownership()
            budget = self._dispatch_budget()
            if budget.blocked:
                break
            share = max(1, budget.remaining)
            room = self.__buffer_room()
            if room is not None:
                if room <= 0:
                    break
                share = min(share, room)
            per_lane = max(1, share // len(lanes))
            progressed = False
            for topic in list(lanes):
                if not self.running:
                    return processed_any
                try:
                    pending = await self.__own_unheld_pending_payloads(topic, limit=per_lane)
                except Exception as e:
                    self.logger.error(
                        "Error inspecting own PEL on %s: %s",
                        topic,
                        error_text(e),
                    )
                    pending = []
                pending = [(m, f) for m, f in pending if (topic, m) not in tried]
                if not pending:
                    lanes.remove(topic)
                    continue
                for message_id, fields in pending:
                    if not self.running:
                        return processed_any
                    if self._dispatch_budget().blocked:
                        break
                    tried.add((topic, message_id))
                    if await self.__recover_entry(topic, message_id, fields, owned=True):
                        processed_any = True
                        progressed = True
            if not progressed:
                break

        for topic in topics:
            await self._cleanup_empty_consumers(topic)

        if processed_any:
            self.logger.info("Processed pending messages from PEL")
        return processed_any

    def __buffer_room(self) -> int | None:
        """Free places in the buffer, or None when there is no scheduler."""
        scheduler = self._scheduler
        if scheduler is None:
            return None
        return (
            self.fair_scheduler_config.max_buffered_messages
            - scheduler.pending_count
            - len(self._deferred_entries)
        )

    def __lanes_for_room(self, readable: list[str], room: int) -> list[str]:
        """The lanes one read takes so that an entry from each fits in ``room`` places (COUNT is per stream): all
        of them when they fit, else ``room`` of them after the last lane such a read took. The cursor is in topic
        order, which never changes, so a readable set that changes between reads cannot skip a lane for good."""
        if room >= len(readable):
            return readable
        topics = list(self.config.topics)
        start = self._read_offset % len(topics)
        wanted = set(readable)
        chosen = [t for t in topics[start:] + topics[:start] if t in wanted][:room]
        self._read_offset = topics.index(chosen[-1]) + 1
        return chosen

    def __held_count_by_stream(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for stream, _message_id in self._held_entries:
            counts[stream] = counts.get(stream, 0) + 1
        return counts

    def __pending_by_owner(self, summary: object) -> tuple[int, int]:
        """(this consumer's, everyone else's) pending count from an XPENDING
        summary reply."""
        if not isinstance(summary, dict):
            return 0, 0
        own = 0
        others = 0
        for consumer in summary.get("consumers") or []:
            if isinstance(consumer, dict):
                name = consumer.get("name", consumer.get(b"name"))
                count = consumer.get("pending", consumer.get(b"pending", 0))
            else:
                name, count = consumer[0], consumer[1]
            if isinstance(name, bytes):
                name = name.decode()
            if str(name) == self.consumer_name:
                own += int(count)
            else:
                others += int(count)
        return own, others

    def __release_for_room(self, protect: str) -> Callable[[], None] | None:
        """Give up one held entry so a lane holding nothing can be served.

        Taken from the lane this consumer holds most entries from: its
        newest parked entry, else its newest buffered one. The entry stays in
        the pending list, unheld, and comes back through recovery once there
        is room. Returns a callable that takes it back, for when the entry
        it made room for did not need the room after all, or None when there
        was nothing to give up.
        """
        scheduler = self._scheduler
        if scheduler is None:
            return None
        counts = self.__held_count_by_stream()
        counts.pop(protect, None)
        if not counts:
            return None
        donor = max(counts, key=lambda stream: counts[stream])

        for index in range(len(self._deferred_entries) - 1, -1, -1):
            entry = self._deferred_entries[index]
            if entry[0] == donor:
                del self._deferred_entries[index]
                self._held_entries.discard((entry[0], entry[1]))

                def restore_parked(
                    entry: tuple[str, str, dict[str, str], StreamMessage, FairnessKey, float] = entry,
                    index: int = index,
                ) -> None:
                    self._deferred_entries.insert(
                        min(index, len(self._deferred_entries)), entry
                    )
                    self._held_entries.add((entry[0], entry[1]))

                return restore_parked

        def stream_order(message_id: str) -> tuple[int, ...]:
            try:
                return tuple(int(part) for part in message_id.split("-"))
            except ValueError:
                return (0,)

        candidates = [
            message_id for stream, message_id in self._held_entries if stream == donor
        ]
        if not candidates:
            return None
        victim = max(candidates, key=stream_order)
        removed = scheduler.purge(lambda item: item[0] == donor and item[1] == victim)
        if not removed:
            return None
        self._held_entries.discard((donor, victim))
        stream_name, message_id, fields, parsed, _buffered_at = removed[0]

        def restore_buffered() -> None:
            self.__try_enqueue(stream_name, message_id, fields, parsed)

        return restore_buffered

    async def __only_consumer(self, topics: list[str]) -> bool:
        """Whether no other consumer is listed in this consumer's group on
        any of its lanes (``XINFO CONSUMERS``).

        Read-phase recovery makes room for an entry, by giving up a held one,
        only then. A replaced process's entries come back through the read-time
        reclaim and the drains, after which it is removed from the group.
        """
        for topic in topics:
            try:
                consumers = await self.redis.xinfo_consumers(  # type: ignore
                    topic, self.config.group_id
                )
            except Exception as e:
                self.logger.debug("Could not list consumers of %s: %s", topic, error_text(e))
                return False
            for consumer in consumers or []:
                raw_name = consumer.get("name", consumer.get(b"name"))
                name = raw_name.decode() if isinstance(raw_name, bytes) else str(raw_name)
                if name != self.consumer_name and not self.__gone_and_empty(consumer):
                    return False
        return True

    def __gone_and_empty(self, consumer: Mapping) -> bool:
        """A consumer holding nothing and silent past the claim time: one the
        group used to drop at once. It is now removed only once stopped, but it
        has nothing to share, so it does not count as another consumer."""
        pending = int(consumer.get("pending", consumer.get(b"pending", 0)) or 0)
        idle_ms = int(consumer.get("idle", consumer.get(b"idle", 0)) or 0)
        return pending == 0 and idle_ms >= self.config.claim_min_idle_ms

    async def __recover_while_reading(self) -> None:
        """Re-offer entries pending under this consumer's own name that it
        is not holding, a few at a time, on every read pass.

        They end up there after an at-risk release, or when a read found no
        room. ``_drain_pending`` only runs once the streams go idle, and
        during a long first sync they never do -- and while the buffer is
        full the read pass does not even poll. So this runs before the
        full-buffer check, at most once per ``_RECOVERY_INTERVAL_SECONDS``
        and ``_RECOVERY_BATCH`` entries:

        - With room in the buffer, lanes that have unheld entries are served
          in turn, a share each.
        - With the buffer full, only lanes this consumer holds nothing from
          are served, and each entry taken back first gives up one held
          entry from the lane it holds most from (``__release_for_room``).
          A full buffer of one connector can no longer lock the others out.

        It never claims another consumer's entries: each is reasserted with a
        check-and-claim script that refuses one a peer took meanwhile. With
        other consumers in the group it serves only while there is room; the
        displacing branch runs only while this consumer is alone
        (``__only_consumer``).
        An XPENDING summary per lane decides where to look; it is cheap and
        changes nothing.
        """
        scheduler = self._scheduler
        if self.redis is None:
            return
        now = time.monotonic()
        if now - self._last_recovery < _RECOVERY_INTERVAL_SECONDS:
            return
        self._last_recovery = now

        topics = list(self.config.topics)
        if not topics:
            return
        # Beside other consumers too: then this is the only path that brings
        # back an entry this consumer owns but does not hold while traffic
        # flows (the retry list is bounded). Only with room, though: making
        # room by giving up a held entry is kept to a consumer on its own.
        alone = await self.__only_consumer(topics)
        start = self._recovery_lane_offset % len(topics)
        self._recovery_lane_offset += 1
        topics = topics[start:] + topics[:start]

        held_by_stream = self.__held_count_by_stream()
        in_flight = self._in_flight_count_by_stream()
        # Distinct ids, not a sum of counts: one entry can be in two of these
        # at once (buffered or in flight while it waits), and subtracted twice
        # it hides the lane's one unheld entry. A lane whose only unheld
        # entries wait for their records has nothing to recover; counted as
        # unheld, a full buffer would give up a held entry of another lane for
        # room nothing then uses.
        unheld: set[str] = set()
        for topic in topics:
            try:
                summary = await self.redis.xpending(topic, self.config.group_id)  # type: ignore
            except Exception as e:
                self.logger.debug("Could not summarise pending list of %s: %s", topic, error_text(e))
                continue
            own, _others = self.__pending_by_owner(summary)
            # Taken after the summary: a waiter woken while XPENDING ran is
            # no longer subtracted, so its lane is not skipped for it.
            tracked = self._tracked_ids_by_stream().get(topic, set())
            tracked.update(m for s, m in self._held_entries if s == topic)
            if own - len(tracked) > 0:
                unheld.add(topic)
            elif own > 0 and await self.__tracked_ids_may_be_stale(topic, now):
                # The counts say nothing is unheld, but an id tracked here may
                # have left this consumer's pending list since (a peer claimed
                # it, or it was acknowledged) before the refresh forgets it;
                # subtracted anyway, it hides an entry that is unheld.
                unheld.add(topic)
        if not unheld:
            return

        # Without a scheduler (both read loops call this) room is the dispatch
        # budget, and there is nothing held to give up.
        room = self.__buffer_room() if scheduler is not None else self._dispatch_budget().remaining
        room = room or 0
        if room > 0:
            lanes = [t for t in topics if t in unheld]
            limit = min(_RECOVERY_BATCH, room)
        elif alone and scheduler is not None:
            lanes = [
                t
                for t in topics
                if t in unheld and held_by_stream.get(t, 0) + in_flight.get(t, 0) == 0
            ]
            limit = _RECOVERY_BATCH
        else:
            return
        if not lanes:
            return

        per_lane = max(1, limit // len(lanes))
        taken = 0
        for topic in lanes:
            if taken >= limit or not self.running:
                break
            want = min(per_lane, limit - taken)
            try:
                found = await self.__own_unheld_pending_payloads(
                    topic, limit=want, ignore_budget=True
                )
            except Exception as e:
                self.logger.debug("Could not recover pending entries on %s: %s", topic, error_text(e))
                continue
            for message_id, fields in found:
                undo = None
                if scheduler is None:
                    if self._dispatch_budget().remaining <= 0:
                        break
                elif not self.__buffer_has_room():
                    undo = self.__release_for_room(topic)
                    if undo is None:
                        break
                if await self.__recover_entry(topic, message_id, fields, owned=True):
                    taken += 1
                if undo is not None and (topic, message_id) not in self._held_entries:
                    # The room went unused (the entry was acknowledged, could
                    # not be taken, or waits for its record again): give the
                    # donor its place back. Not __already_held: a waiting
                    # entry counts there without taking a place.
                    undo()
        if taken:
            self.logger.info(
                "Recovered %d of this consumer's own pending entry(ies) while reading",
                taken,
            )

    async def __reclaim_while_reading(self) -> None:
        """Take over what stopped consumers left pending, on the read pass.

        ``_drain_pending`` claims such entries too, but only after every lane
        has been quiet for several polls in a row, which steady traffic never
        allows. Only consumers silent for ``stopped_consumer_after_ms`` are
        taken from, one targeted ``XCLAIM`` page at a time (with the claim
        idle time as its guard), so an entry a live consumer is holding or
        working on is never claimed and never has a delivery counted. It runs
        only once the read pass knows the buffer is not full, and leaves a
        quarter of it free (``__reclaim_allowance``), so new events of other
        connectors still get in and are scheduled fairly beside the backlog.
        A look finding nothing waits a third of the claim window before the
        next.
        """
        if self.redis is None or not self.config.topics or self._dispatch_budget().blocked:
            return
        interval = (
            _RECOVERY_INTERVAL_SECONDS
            if self._reclaim_found
            else self.__ownership_refresh_interval()
        )
        now = time.monotonic()
        if now - self._last_reclaim < interval:
            return
        allowance = self.__reclaim_allowance()
        if allowance <= 0:
            return
        self._last_reclaim = now

        start = self._reclaim_lane_offset % len(self.config.topics)
        self._reclaim_lane_offset += 1
        lanes = self.config.topics[start:] + self.config.topics[:start]
        taken = 0
        found = False
        for topic in lanes:
            if not self.running:
                break
            if taken >= allowance:
                found = True
                break
            owners = await self.__stopped_owners(topic)
            for name, pending in owners:
                if pending == 0:
                    await self.__remove_if_stopped(topic, name)
                    continue
                found = True
                if taken < allowance:
                    taken += await self.__reclaim_from(topic, name, allowance - taken)
        self._reclaim_found = found
        self.__note_reclaimed(taken, now)

    def __reclaim_allowance(self) -> int:
        """How many entries this look may claim: the free room in the buffer
        (or, without a scheduler, the dispatch budget) less a headroom kept
        for new events, within the per-look cap."""
        budget = self._dispatch_budget()
        # Each claim may end up remembered for a retry; never claim past what
        # that list can hold, or a forgotten entry would stay pending here.
        retry_room = self.__retry_room()
        if self._scheduler is None:
            headroom = _headroom(budget.total_ceiling)
            return min(budget.remaining - headroom, _RECLAIM_PER_LOOK, retry_room)
        room = (self.__buffer_room() or 0) - self.__buffer_headroom()
        return min(room, budget.remaining, _RECLAIM_PER_LOOK, retry_room)

    async def __stopped_owners(self, topic: str) -> list[tuple[str, int]]:
        """Other consumers on ``topic`` silent past ``stopped_consumer_after_ms``,
        with their pending counts."""
        try:
            consumers = await self.redis.xinfo_consumers(topic, self.config.group_id)  # type: ignore[union-attr]
        except Exception as e:
            self.logger.debug("Could not list consumers of %s: %s", topic, error_text(e))
            return []
        stopped: list[tuple[str, int]] = []
        for consumer in consumers or []:
            name = _text(consumer.get("name", consumer.get(b"name")))
            idle_ms = int(consumer.get("idle", consumer.get(b"idle", 0)) or 0)
            if name != self.consumer_name and idle_ms > self.stopped_consumer_after_ms():
                stopped.append((name, int(consumer.get("pending", consumer.get(b"pending", 0)) or 0)))
        return stopped

    async def __reclaim_from(self, topic: str, owner: str, limit: int) -> int:
        """Claim up to ``limit`` of ``owner``'s pending entries on ``topic`` and
        hand each on. The claim itself refuses an entry idle for less than
        ``stopped_consumer_after_ms`` (its owner refreshed it, so it is alive),
        and this stops there."""
        taken = 0
        while taken < limit and self.running:
            # Re-read each page: a failed handoff in this look, of a body or of
            # an entry left without one, takes a place in the retry list.
            want = min(limit - taken, _RECLAIM_PAGE, self.__retry_room())
            if want <= 0:
                return taken
            try:
                listed = await self.redis.xpending_range(  # type: ignore[union-attr]
                    topic, self.config.group_id, min="-", max="+", count=want, consumername=owner
                )
                ids = [_text(entry["message_id"]) for entry in listed or []]
                if not ids:
                    return taken
                claimed = await self.redis.xclaim(  # type: ignore[union-attr]
                    topic,
                    self.config.group_id,
                    self.consumer_name,
                    min_idle_time=self.stopped_consumer_after_ms(),
                    message_ids=ids,
                )
            except Exception as e:
                self.logger.warning("Could not reclaim %s's entries on %s: %s", owner, topic, error_text(e))
                return taken
            bodies = [
                (_text(m), f) for m, f in claimed or [] if m is not None and f is not None
            ]
            for message_id, fields in bodies:
                await self.__recover_entry(topic, message_id, fields, owned=False)
            taken += len(bodies)
            returned = {message_id for message_id, _fields in bodies}
            await self.__ack_claimed_without_body(topic, [i for i in ids if i not in returned])
            if len(bodies) < len(ids):
                return taken
        return taken

    async def __ack_claimed_without_body(self, topic: str, candidates: list[str]) -> None:
        """Acknowledge requested ids the claim left pending under this consumer
        with no entry to hand on.

        Before Redis 7.0, XCLAIM of a trimmed or deleted entry moves its id to
        the claimer and replies with an empty slot (no id), so it would sit at
        the head of the lane held by a live consumer. An id that is absent for
        another reason (its owner refreshed it, so the claim refused it) is
        still that owner's and is left alone: only ids now pending under this
        consumer are acknowledged.
        """
        for message_id in candidates:
            try:
                if await self.__pending_here(topic, message_id):
                    await self.redis.xack(topic, self.config.group_id, message_id)  # type: ignore[union-attr]
            except Exception as e:
                self.logger.warning(
                    "Could not acknowledge trimmed entry %s on %s: %s", message_id, topic, error_text(e)
                )
                self.__remember_unhanded(topic, message_id, gone=True)

    async def __remove_if_stopped(self, topic: str, name: str) -> None:
        """Remove a stopped consumer that holds nothing, checked and removed in
        one step so a consumer that reads between the two keeps its entries."""
        try:
            removed = await self.redis.eval(  # type: ignore[union-attr]
                _REMOVE_STOPPED_CONSUMER_SCRIPT,
                1,
                topic,
                self.config.group_id,
                name,
                self.stopped_consumer_after_ms(),
            )
        except Exception as e:
            self.logger.debug("Could not remove consumer %s from %s: %s", name, topic, error_text(e))
            return
        if int(removed or 0) == 1:
            self.logger.info(
                "Removed consumer %s from %s on %s: nothing pending, silent for over %.0fs",
                name,
                self.config.group_id,
                topic,
                self.stopped_consumer_after_ms() / 1000,
            )

    def __note_reclaimed(self, taken: int, now: float) -> None:
        """One line a minute at most while reclaiming, not one per look."""
        self._reclaimed_unlogged += taken
        if not self._reclaimed_unlogged or now - self._reclaim_logged_at < _RECLAIM_LOG_EVERY_SECONDS:
            return
        self.logger.info(
            "Reclaimed %d pending entry(ies) from stopped consumers since the last report",
            self._reclaimed_unlogged,
        )
        self._reclaimed_unlogged = 0
        self._reclaim_logged_at = now

    def __retry_not_before(self, parsed: StreamMessage) -> float | None:
        not_before = parsed.payload.get("_retry_not_before")
        if not not_before:
            return None
        try:
            return float(not_before)
        except (TypeError, ValueError):
            return None

    def __pending_scan_pages(self, topic: str) -> int:
        """Pages an own-pending-list scan may read on ``topic``.

        The entries this consumer holds and works on sit in that list too,
        so the scan has to be able to page past all of them: one full buffer
        plus the stream's in-flight and waiting entries, and a page to spare. Never
        fewer than ``_PENDING_SCAN_MAX_PAGES``.
        """
        page_size = max(self.config.batch_size, _PENDING_SCAN_PAGE)
        tracked = (
            self.fair_scheduler_config.max_buffered_messages
            + self._in_flight_count_by_stream().get(topic, 0)
            + len(self._record_waits_by_stream(not_due_only=False).get(topic, []))
        )
        return max(_PENDING_SCAN_MAX_PAGES, math.ceil(tracked / page_size) + 1)

    async def __has_unheld_pending(self, topic: str) -> bool:
        """Whether this consumer's pending list holds anything it is not
        already tracking.

        Inspected with XPENDING, which is read-only and does not touch
        delivery counts, unlike the XREADGROUP recovery read it guards.
        """
        if self.redis is None:
            return False

        # Paged rather than a single window: held entries stay in the pending
        # list by design and have the lowest ids, so they occupy the head of
        # it. A one-shot scan the size of a read batch would see nothing but
        # held entries as soon as there are that many, and conclude there is
        # nothing to recover -- switching Phase 2 off for as long as the
        # buffer stays populated.
        page_size = max(self.config.batch_size, _PENDING_SCAN_PAGE)
        cursor = "-"
        for _ in range(self.__pending_scan_pages(topic)):
            try:
                details = await self.redis.xpending_range(  # type: ignore
                    topic,
                    self.config.group_id,
                    min=cursor,
                    max="+",
                    count=page_size,
                    consumername=self.consumer_name,
                )
            except Exception as e:
                # Fail open: a failed inspection must not stop recovery.
                self.logger.debug(
                    "Could not inspect pending list on %s: %s", topic, error_text(e)
                )
                return True
            if not isinstance(details, list) or not details:
                return False
            last_id = cursor
            for detail in details:
                message_id = self._pending_detail_id(detail) if isinstance(detail, dict) else None
                if not message_id:
                    continue
                last_id = message_id
                if not self.__already_held(message_id, topic):
                    return True
            if len(details) < page_size:
                return False
            cursor = f"({last_id}"
        # Out of pages while they were still full: something may lie beyond.
        return True

    async def __own_unheld_pending_payloads(
        self, topic: str, limit: int | None = None, *, ignore_budget: bool = False
    ) -> list[tuple[str, dict[str, str]]]:
        """Payloads for this consumer's pending entries that are not already
        held or in flight.

        XPENDING lists them without incrementing ``times_delivered``;
        XRANGE loads the envelope the same way. XREADGROUP id=0 is what
        used to live here and is what burned the delivery backstop.
        """
        if self.redis is None:
            return []

        if ignore_budget:
            # Buffering, not dispatching: the dispatch budget does not apply.
            remaining = max(1, limit or 1)
        else:
            budget = self._dispatch_budget()
            if budget.blocked:
                return []
            remaining = max(1, budget.remaining)
            if limit is not None:
                remaining = min(remaining, max(1, limit))
        page_size = max(self.config.batch_size, _PENDING_SCAN_PAGE)
        found: list[tuple[str, dict[str, str]]] = []
        pages = self.__pending_scan_pages(topic)
        # Resumed after the last entry examined, wrapping round to the head
        # only once the scan has truly reached the end of the list: entries
        # at the head that keep failing (their handoff, or the ack of a gone
        # one) would otherwise fill every scan, and one behind them would
        # never be reached. Whatever the exit -- limit reached, page budget
        # used up, an error -- the next scan carries on from here.
        resume = self._own_scan_resume.get(topic, "-")
        segments = [(resume, "+")] if resume == "-" else [(resume, "+"), ("-", resume[1:])]
        last_examined: str | None = None
        reached_end = False
        raised = False
        try:
            for low, high in segments:
                cursor = low
                while True:
                    if pages <= 0:
                        return found
                    pages -= 1
                    details = await self.redis.xpending_range(  # type: ignore
                        topic,
                        self.config.group_id,
                        min=cursor,
                        max=high,
                        count=page_size,
                        consumername=self.consumer_name,
                    )
                    if not isinstance(details, list) or not details:
                        break
                    for detail in details:
                        message_id = self._pending_detail_id(detail) if isinstance(detail, dict) else None
                        if not message_id:
                            continue
                        last_examined = message_id
                        if self.__already_held(message_id, topic):
                            continue
                        entries = await self.redis.xrange(  # type: ignore
                            topic, min=message_id, max=message_id, count=1
                        )
                        if not entries:
                            # Trimmed or deleted: nothing left to process, and
                            # pending here it would hold its lane's head.
                            await self.__ack_claimed_without_body(topic, [message_id])
                            continue
                        _entry_id, fields = entries[0]
                        found.append((message_id, fields))
                        if len(found) >= remaining:
                            return found
                    if len(details) < page_size:
                        break
                    cursor = f"({last_examined}"
            reached_end = True
            return found
        except Exception as e:
            raised = True
            if not found:
                raise
            # Entries already read are handed on, not dropped: the callers
            # discard everything when the scan raises, and the cursor is past
            # them, so they would wait for the scan to wrap round the list.
            self.logger.warning(
                "Pending scan on %s stopped after %d entries: %s", topic, len(found), error_text(e)
            )
            return found
        finally:
            if reached_end:
                self._own_scan_resume[topic] = "-"
            elif raised and found:
                # The entry that raised is examined again on the next scan.
                self._own_scan_resume[topic] = f"({found[-1][0]}"
            elif last_examined is not None:
                # Stepping past it keeps one entry that keeps failing from
                # filling every scan.
                self._own_scan_resume[topic] = f"({last_examined}"

    async def __reclaim_for_dispatch(self, topic: str, message_id: str) -> bool:
        """Reassert ownership of a PEL entry before dispatching it; False if it
        is no longer this consumer's (acknowledged, or claimed by a peer).

        Own-pending recovery discovers entries with read-only XPENDING + XRANGE,
        so the entry's idle timer is never reset by the scan itself, and a
        peer's XAUTOCLAIM can take it between the scan and the dispatch. The
        check and the ``XCLAIM JUSTID`` (idle reset, no delivery counted) run
        in one script (``_REASSERT_OWN_SCRIPT``), so a peer's claim is never
        taken back -- which is what lets this recovery run beside other
        consumers.
        """
        if self.redis is None:
            return False
        try:
            done = await self.redis.eval(  # type: ignore[union-attr]
                _REASSERT_OWN_SCRIPT, 1, topic, self.config.group_id, self.consumer_name, message_id
            )
        except Exception as e:
            self.logger.debug(
                "Could not reclaim %s on %s before dispatch: %s",
                message_id, topic, error_text(e),
            )
            return False
        return int(done or 0) == 1

    async def __refresh_held_ownership(self) -> None:
        """Reset the idle timer on entries this consumer is holding.

        A buffered or parked entry is un-ACKed, so Redis counts it as idle
        and it becomes claimable once it passes ``claim_min_idle_ms`` --
        by a peer replica, or by this consumer's own recovery pass. Either
        way the claim itself increments ``times_delivered``, which the
        dead-letter backstop reads as a failed attempt, so entries that are
        merely waiting their turn get dead-lettered after a few passes.

        ``XCLAIM ... JUSTID`` is the documented way out: it resets idle time
        without incrementing the delivery counter, and re-claiming an entry
        we already own is a no-op otherwise. A stream whose refresh succeeds
        is recorded as confirmed, which is what ``__sweep_stale_buffered``
        judges risk by.
        """
        platform_events.emit("indexing.consumer.polled", broker="redis")
        in_flight = self._in_flight_by_stream()
        if self.redis is None or not (self._held_entries or in_flight or self._record_waits):
            return
        interval = self.__ownership_refresh_interval()
        now = time.monotonic()
        if now - self._last_ownership_refresh < interval:
            return
        self._last_ownership_refresh = now

        # Entries being processed too: left to go idle, a long one (a large
        # parse) is claimed again every claim window, by a peer or by this
        # consumer's own recovery, each claim counting a delivery. Entries
        # waiting for their record too, which wait as long as that record's run.
        waits = self._record_waits_by_stream(not_due_only=False)
        by_stream: dict[str, list[str]] = {
            stream: list(message_ids) for stream, message_ids in in_flight.items()
        }
        for stream, message_id in self._held_entries:
            by_stream.setdefault(stream, []).append(message_id)
        for stream, message_ids in waits.items():
            by_stream.setdefault(stream, []).extend(message_ids)
        for stream, message_ids in by_stream.items():
            unique = list(dict.fromkeys(message_ids))
            # Waits only (not also held or in flight) have their body checked:
            # an entry being worked on already has its body in hand.
            working = set(message_ids[: len(message_ids) - len(waits.get(stream, ()))])
            batches = [
                (check, ids[start:start + _REFRESH_CLAIM_CHUNK])
                for check, ids in (
                    ("0", [i for i in unique if i in working]),
                    ("1", [i for i in unique if i not in working]),
                )
                for start in range(0, len(ids), _REFRESH_CLAIM_CHUNK)
            ]
            failed = 0
            lost = 0
            for body_check, chunk in batches:
                try:
                    # Only what is still pending under this consumer: a peer
                    # that claimed an entry while this one stalled past the
                    # claim window keeps it. A plain XCLAIM took it back, and
                    # the peer's own dispatch then skipped it as not its own.
                    reply = await self.redis.eval(  # type: ignore[union-attr]
                        _REFRESH_OWN_SCRIPT, 1, stream, self.config.group_id, self.consumer_name,
                        body_check, *chunk,
                    )
                except Exception as e:
                    failed += len(chunk)
                    self.logger.warning(
                        "Could not refresh ownership of %d held entry(ies) on %s: %s",
                        len(chunk),
                        stream,
                        error_text(e),
                    )
                    continue
                if not isinstance(reply, (list, tuple)):
                    continue
                still_ours = {_text(i) for i in reply}
                lost += sum(1 for message_id in chunk if message_id not in still_ours)
                if stream in waits:
                    self.__confirm_record_waits(stream, chunk, still_ours, now)
            if not failed:
                self._ownership_confirmed_at[stream] = now
            if lost:
                self.logger.info(
                    "%d entry(ies) on %s are no longer pending under this consumer "
                    "(acknowledged, trimmed, or claimed by another consumer); not taken back",
                    lost,
                    stream,
                )
        if self._record_waits:
            self.__release_record_waits_at_risk(self.__ownership_risk_after(), now)

    def __buffer_has_room(self) -> bool:
        """Whether anything more can be held in memory.

        Buffered and parked entries share one budget: it is what bounds this
        consumer's memory, so it cannot be an allowance each of them gets.
        """
        scheduler = self._scheduler
        if scheduler is None:
            return False
        held = scheduler.pending_count + len(self._deferred_entries)
        return held < self.fair_scheduler_config.max_buffered_messages

    def __recovery_claim_budget(self, pipeline_capacity: int) -> int:
        """How many pending entries recovery may claim right now.

        XAUTOCLAIM increments ``times_delivered`` for **every** entry it
        returns, and the dead-letter backstop reads that count as failed
        attempts. Claiming a batch and then stopping part-way through it --
        because capacity ran out -- therefore burns delivery attempts on
        entries nothing ever tried to process, and dead-letters healthy
        records after a couple of restarts. Claim only what there is room to
        take responsibility for.
        """
        budget = max(0, pipeline_capacity)
        scheduler = self._scheduler
        if scheduler is not None:
            budget = min(budget, max(0, (self.__buffer_room() or 0) - self.__buffer_headroom()))
        return min(10, budget, self.__retry_room())

    def __buffer_headroom(self) -> int:
        """Buffer places recovery leaves free for new events. Filled to the last
        place, every read pass found the buffer full and read nothing, so other
        connectors' new events waited behind a whole recovered backlog."""
        return _headroom(self.fair_scheduler_config.max_buffered_messages)

    def __already_held(self, message_id: str, stream_name: str | None = None) -> bool:
        """Whether this consumer is already responsible for an entry.

        Buffered and parked entries stay un-ACKed in the pending list on
        purpose, so the recovery path sees them and would claim them again.
        Every claim increments Redis's ``times_delivered``, which the
        dead-letter backstop reads as a failed attempt -- so re-claiming
        entries that are merely waiting their turn dead-letters healthy
        records, and duplicates the work besides.

        An entry waiting for its record counts until it is due: recovery
        offering it again would only find the record still busy.
        """
        if stream_name is None:
            return (
                any(held_id == message_id for _stream, held_id in self._held_entries)
                or self._is_in_flight(message_id)
                or self._is_waiting_for_record(message_id)
            )
        return (
            (stream_name, message_id) in self._held_entries
            or self._is_in_flight(message_id, stream_name)
            or self._is_waiting_for_record(message_id, stream_name)
        )

    def __publish_scheduler_metrics(self) -> None:
        """Gauges, refreshed once per consume iteration. Never allowed to
        take the consume loop down."""
        scheduler = self._scheduler
        if scheduler is None:
            return
        try:
            platform_events.emit(
                "indexing.scheduler.measured",
                broker="redis",
                pending=scheduler.pending_count,
                active_by_level={
                    "org": scheduler.active_count_at(0),
                    "connector": scheduler.active_entity_count,
                },
            )
            platform_events.emit("indexing.lanes.paused_counted", broker="redis", count=len({stream for stream, *_r in self._deferred_entries}))
            for tier, count in self.gate_waiters.snapshot().items():
                platform_events.emit("indexing.gate.waiters_counted", broker="redis", tier=tier.value, count=count)
        except Exception as e:
            self.logger.debug("Failed to publish scheduler metrics: %s", error_text(e))

    async def __drain_deferred(self) -> None:
        """Re-offer entries parked for want of buffer room, oldest first.

        One key still being full must not hold back another key's parked
        entries -- that would re-create, inside this consumer, exactly the
        head-of-line blocking lanes exist to remove. So the pass walks every
        parked entry, and only skips further entries belonging to a key that
        has already failed this round, which is what keeps each key's own
        entries in arrival order.
        """
        parked = self._deferred_entries
        scheduler = self._scheduler
        if not parked or scheduler is None:
            return
        # Keyed by entity, not by leaf: the per-entity cap is what refused
        # these, and it spans every tier leaf of one connector.
        still_full: set[FairnessKey] = set()
        kept: deque[
            tuple[str, str, dict[str, str], StreamMessage, FairnessKey, float]
        ] = deque()
        for entry in parked:
            stream_name, message_id, fields, parsed, key, _parked_at = entry
            entity = scheduler.entity_key(key)
            if entity in still_full:
                kept.append(entry)
                continue
            if self.__try_enqueue(stream_name, message_id, fields, parsed):
                continue
            still_full.add(entity)
            kept.append(entry)
        self._deferred_entries = kept

    def __ownership_refresh_interval(self) -> float:
        return max(1.0, (self.config.claim_min_idle_ms / 1000.0) / 3.0)

    def __ownership_risk_after(self) -> float:
        """Seconds without a confirmed ownership refresh after which a held
        entry is at risk: two refreshes missed, and at least
        ``_AT_RISK_FRACTION`` of the idle-claim window gone."""
        return max(
            (self.config.claim_min_idle_ms / 1000.0) * _AT_RISK_FRACTION,
            2 * self.__ownership_refresh_interval(),
        )

    def __sweep_stale_buffered(self) -> None:
        """Release held entries whose ownership is at risk, and only those.

        A buffered or parked entry is un-ACKed, so Redis counts it as idle,
        and a peer replica's XAUTOCLAIM may take it once it passes
        ``claim_min_idle_ms``. ``__refresh_held_ownership`` resets that idle
        time every third of the window, so while the refresh works no peer
        can take an entry, however long it waits for its turn; age alone is
        no reason to let it go. Releasing an entry used to happen at a fixed
        dwell budget, and a released entry only came back when the stream
        went idle -- which, during a long sync, it never does -- so whole
        connectors stopped indexing.

        An entry is at risk when its stream's ownership has not been
        confirmed for ``__ownership_risk_after`` seconds: refreshes have
        failed, and a peer may be about to claim it. It is released (the
        pending entry is left as it is), so this consumer does not dispatch
        work another replica now owns; read-phase recovery takes it back if
        no one else does. A single consumer whose refresh keeps working
        never releases anything.
        """
        scheduler = self._scheduler
        if scheduler is None:
            return
        risk_after = self.__ownership_risk_after()
        now = time.monotonic()

        def at_risk(stream: str, held_since: float) -> bool:
            confirmed = max(held_since, self._ownership_confirmed_at.get(stream, 0.0))
            return now - confirmed >= risk_after

        dropped = scheduler.purge(lambda item: at_risk(item[0], item[4]))
        for stream, message_id, *_rest in dropped:
            self._held_entries.discard((stream, message_id))

        stale_parked = [e for e in self._deferred_entries if at_risk(e[0], e[5])]
        if stale_parked:
            self._deferred_entries = deque(
                e for e in self._deferred_entries if not at_risk(e[0], e[5])
            )
            for stream, message_id, *_rest in stale_parked:
                self._held_entries.discard((stream, message_id))

        released = len(dropped) + len(stale_parked)
        if released:
            platform_events.emit("indexing.dwell.exceeded", broker="redis", count=released)
            self.logger.warning(
                "Released %d held entry(ies) whose ownership could not be "
                "confirmed for %.0fs, before another replica's idle claim "
                "(after %.0fs) can take them; recovery picks them up again "
                "if no one else does",
                released,
                risk_after,
                self.config.claim_min_idle_ms / 1000.0,
            )

    async def __enqueue_message(
        self, stream_name: str, message_id: str, fields: dict[str, str]
    ) -> None:
        """Parse a freshly read entry and hand it to the scheduler."""
        parsed = await self._parse_message(message_id, fields, stream_name)
        await self.__enqueue_parsed(stream_name, message_id, fields, parsed)

    async def __enqueue_parsed(
        self,
        stream_name: str,
        message_id: str,
        fields: dict[str, str],
        parsed: StreamMessage | None,
    ) -> None:
        """Hand a freshly read, already parsed entry to the scheduler."""
        if parsed is None:
            # No recordId can be recovered from an envelope that would not
            # parse. The entry itself is not logged: it carries the whole
            # record payload, and XACK leaves it in the stream, so XRANGE on
            # the id below retrieves it without putting customer data in the
            # logs. The size is here because a truncated write is the usual
            # cause.
            self.logger.warning(
                "Unparseable message %s from stream %s (%d byte payload); "
                "acknowledging without retry",
                message_id,
                stream_name,
                len(fields.get(_MESSAGE_VALUE_FIELD, "") or ""),
            )
            await notify_abandoned(
                self.disposition_sink,
                self.logger,
                None,
                reason=f"unparseable envelope on {stream_name}",
                attempts=1,
            )
            try:
                await self._ack_message(stream_name, message_id)
            except RedisAcknowledgementError as exc:
                self.logger.warning("%s", error_text(exc))
                return
            await self._clear_retry_tracking(message_id)
            return

        await self.__dispatch_or_enqueue(stream_name, message_id, fields, parsed)

    async def __dispatch_or_enqueue(
        self,
        stream_name: str,
        message_id: str,
        fields: dict[str, str],
        parsed_message: "StreamMessage | None" = None,
    ) -> None:
        """Route an already-parsed, already-delivered entry to the scheduler
        (fair scheduling enabled) or straight to processing (disabled).

        Shared by the read phase and ``_drain_pending``'s two recovery
        phases, so PEL-recovered entries are just as subject to fair
        ordering as freshly read ones.
        """
        scheduler = self._scheduler
        if scheduler is None:
            # Exact pre-existing call signature/behavior when disabled.
            await self._start_processing_task(stream_name, message_id, fields)
            return

        parsed = parsed_message or await self._parse_message(message_id, fields, stream_name)
        if parsed is None:
            return

        # Metered here, on the first offer only: __try_enqueue is re-run for
        # every parked entry on every read iteration, so counting there would
        # inflate both of these without bound while an entry waits.
        for field, level in zip(
            self.fair_scheduler_config.key_fields,
            self.key_extractor.extract(parsed),
            strict=False,
        ):
            if level == _DEFAULT_KEY_LEVEL:
                platform_events.emit("indexing.fairness_key.missed", broker="redis", key_field=field)

        if not self.__try_enqueue(stream_name, message_id, fields, parsed):
            platform_events.emit("indexing.read.deferred", broker="redis", reason="no_buffer_room")
            if not self.__buffer_has_room():
                # Nothing left to hold it with. Left un-ACKed and untracked so
                # the pending list keeps it and recovery picks it up later --
                # parking it anyway would put this consumer's memory use above
                # the budget that bounds it.
                return
            # No room for this key (or for anything). The entry stays
            # un-ACKed in this consumer's PEL and is re-offered at the top of
            # the next read iteration. It is never re-published to the tail
            # of the stream: XACK does not delete a stream entry, so bouncing
            # messages grows the stream toward its MAXLEN trim point, which
            # discards entries nobody has consumed.
            self._held_entries.add((stream_name, message_id))
            self._deferred_entries.append(
                (
                    stream_name,
                    message_id,
                    fields,
                    parsed,
                    self.key_extractor.extract(parsed),
                    time.monotonic(),
                )
            )

    def __try_enqueue(
        self,
        stream_name: str,
        message_id: str,
        fields: dict[str, str],
        parsed: StreamMessage,
    ) -> bool:
        """Offer one owned entry to the scheduler. False means no buffer room."""
        scheduler = self._scheduler
        if scheduler is None:
            return False
        not_before = self.__retry_not_before(parsed)
        key = self.key_extractor.extract(parsed)
        result = scheduler.enqueue(
            key,
            (stream_name, message_id, fields, parsed, time.monotonic()),
            not_before=not_before,
            order_key=concurrency.work_key(parsed.payload, "") or None,
        )
        if result == EnqueueResult.ACCEPTED:
            self._held_entries.add((stream_name, message_id))
            return True
        return False

    async def _xreadgroup_grouped(
        self, streams: dict[str, str], count: int, block_ms: int | None
    ) -> list:
        """One ``XREADGROUP`` per hash-slot group of ``streams`` (R1).

        On standalone every stream is in one group, so this is exactly the
        single call this replaced, with the full ``block_ms`` budget and the
        per-stream ``count`` unaffected (COUNT applies per-stream, not per
        call). On Redis Cluster / MemoryDB, lane streams especially can span
        slots, so each group gets its own call with a fair share of the
        overall block budget -- an empty poll still costs at most
        ``block_ms`` total, not once per group.

        Each group's call is isolated with :func:`asyncio.wait_for` and its
        own try/except: while one slot's node is mid-failover/reconnect, a
        ``ClusterDownError`` (or a client that hangs retrying past its
        stated ``BLOCK`` budget) must not stop *other*, perfectly healthy
        groups from being polled -- seen live on a 3-master cluster where a
        restarted node's group blocked for tens of seconds while the other
        groups' streams sat fully caught-up and unread. A group that fails
        alongside others that succeed does not lose those successful reads:
        once ``XREADGROUP >`` claims a message it will never be handed out
        again by ``>``, only by an own-PEL read, so silently discarding a
        mixed batch here would strand the successful groups' messages until
        the next idle-triggered pending-drain pass (or forever, if new
        messages keep arriving often enough that the idle threshold is never
        reached). The error from the failing group is only re-raised -- so
        the caller's existing backoff kicks in -- when no group produced
        anything at all.
        """
        groups = self._planner.group(list(streams.keys()))
        if not groups:
            # Sleep, don't return straight into the caller's `continue`: with no
            # topics subscribed this path does no I/O at all, so returning
            # immediately spins the consume loop at 100% CPU. The inline
            # XREADGROUP this replaced blocked for `block_ms` in the same
            # state, and the Node consumer keeps an explicit idle sleep here.
            await asyncio.sleep(self.config.block_ms / 1000.0)
            return []

        # None sends no BLOCK, as in redis-py (where 0 blocks forever).
        per_group_block_ms = (
            block_ms if block_ms is None or len(groups) == 1
            else max(1, block_ms // len(groups))
        )
        per_group_timeout_seconds = ((per_group_block_ms or 0) / 1000.0) + 5.0

        combined: list = []
        first_error: Optional[Exception] = None
        for group in groups:
            group_streams = {name: streams[name] for name in group}
            try:
                read = self.redis.xreadgroup(  # type: ignore
                    groupname=self.config.group_id,
                    consumername=self.consumer_name,
                    streams=group_streams,
                    count=count,
                    block=per_group_block_ms,
                )
                # Single group (every standalone deployment) gets no deadline:
                # it exists only to stop one wedged slot starving the others,
                # and with nothing else to protect it just invents a failure
                # whenever the event loop is too busy to service the BLOCK in
                # time. See the matching comment in `consumer.py`.
                results = (
                    await read
                    if len(groups) == 1
                    else await asyncio.wait_for(read, timeout=per_group_timeout_seconds)
                )
            except Exception as e:
                # `type(e).__name__`: `str(asyncio.TimeoutError())` is empty.
                self.logger.warning(
                    "XREADGROUP failed for slot group %s (%d streams): %s: %s",
                    group[0],
                    len(group),
                    type(e).__name__,
                    e,
                )
                first_error = first_error or e
                continue
            if results:
                combined.extend(results)
        if first_error is not None and not combined:
            raise first_error
        return combined

    def __log_backpressure(self, waiting: str, *, saturated: bool, buffer_full: bool = False) -> None:
        """Say what stopped the reads, as the Kafka consumer does. With every index permit out nobody has to be waiting,
        so the waiter counts alone would read as an idle queue. The group says whose reads: one process runs several
        of these consumers on one logger."""
        if saturated:
            reason = "both index pools saturated (no permit free to start another record)"
        elif buffer_full:
            reason = "fair-scheduling buffer full"
        else:
            reason = "too many tasks waiting for indexing admission"
        self.logger.warning(
            "Backpressure engaged: %s; tasks waiting for indexing admission %s; consumer group %s",
            reason, waiting, self.config.group_id,
        )

    async def __read_phase(self) -> None:
        """Read a batch and enqueue each entry into the DRR scheduler."""
        budget = self._dispatch_budget()
        saturated = concurrency.index_gates_saturated(self)
        scheduler = self._scheduler
        if scheduler is None:
            return
        self.__sweep_stale_buffered()
        await self.__publish_heavy_free()
        await self.__shed_heavy_overflow()
        await self.__refresh_queue_age()
        await self.__drain_deferred()
        await self.__recover_while_reading()
        await self.__retry_unhanded_when_due()
        # Parked entries are held in memory too, so they count against the
        # buffer budget -- that budget is what bounds this consumer's memory.
        scheduler_full = (self.__buffer_room() or 0) <= 0

        if budget.blocked or saturated or scheduler_full:
            self._backpressure_active = True
            if self._backpressure_episode.engaged():
                self.__log_backpressure(budget.describe(), saturated=saturated, buffer_full=scheduler_full)
            await self.__wait_for_finish(_BACKPRESSURE_WAIT_SECONDS)
            return
        self._backpressure_active = False
        if self._backpressure_episode.cleared(time.monotonic()):
            self.logger.info("Backpressure cleared: %s; consumer group %s", budget.describe(), self.config.group_id)

        await self.__reclaim_while_reading()
        if not self.__buffer_has_room():
            return

        # Skip lanes holding parked entries, so the shared buffer budget goes
        # to lanes that can still make progress. A lane is a stream here, so
        # skipping one leaves its entries *unread* -- not claimed into this
        # consumer's pending list, where they would start ageing toward
        # another replica's idle-claim window.
        #
        # But never skip every lane. Reading is the only way to discover a
        # key that is not backed up, so if the blocked lanes are the only
        # lanes, keep reading them and park what does not fit: the total
        # buffer, not one key's share of it, is the read-ahead window. Losing
        # that distinction caps read-ahead at max_per_entity_messages, which
        # on a single lane means a big backlog at the head of the stream is
        # never read past and every other key starves -- the exact problem
        # fair scheduling exists to solve.
        blocked_lanes = {stream for stream, *_rest in self._deferred_entries}
        readable = [t for t in self.config.topics if t not in blocked_lanes]
        # Skip the blocked lanes only while another lane is actually
        # producing. Merely *existing* is not enough: with eight lanes
        # configured and traffic on one, the seven idle ones look readable
        # forever, so the busy lane is never read again and every key behind
        # the one that filled up starves -- which is the whole failure fair
        # scheduling is meant to prevent.
        if not readable or not (set(readable) & self._lanes_with_data):
            readable = list(self.config.topics)

        # Bounded by buffer room, not pipeline capacity: reading only what
        # can be dispatched right now keeps the buffer one entry deep, and
        # DRR needs a mixture of keys buffered to interleave anything.
        # Unreachable at 0 -- the scheduler_full check above already
        # returned -- but the clamp keeps the count valid if that guard ever
        # moves. Redis Streams has no poll-interval eviction, so unlike
        # Kafka there is no reason to issue a read with no room for it.
        buffer_room = max(1, self.__buffer_room() or 0)
        short_read = buffer_room < len(readable)
        streams = dict.fromkeys(self.__lanes_for_room(readable, buffer_room), ">")
        # COUNT applies to each stream in the request, not to the call, so
        # reading N lanes with count=C can return N*C entries. Anything past
        # the buffer budget would land in this consumer's pending list with
        # times_delivered incremented and then be neither buffered nor
        # parked -- burning delivery attempts on work it cannot hold.
        per_stream = max(1, buffer_room // max(1, len(streams)))
        extra_budget = self._fairness.extra_read_budget(scheduler) if self._fairness and self._fairness.extra_read_budget else None
        if extra_budget is not None:
            # Only as many extra streams as the budget covers a batch of, from the shared cursor, which then moves to the last read.
            extra = [t for t in streams if _LANE_SUFFIX.sub("", t) in self._fairness.extra_topics]
            topics = list(self.config.topics)
            start = self._read_offset % len(topics)
            chosen = sorted(extra, key=lambda t: (topics.index(t) - start) % len(topics))[: max(0, extra_budget) // min(max(1, self.config.batch_size), per_stream)]
            if chosen:
                self._read_offset = topics.index(chosen[-1]) + 1
            streams = {t: ">" for t in streams if t not in extra or t in chosen}
            if not streams:  # a window of extra streams the budget leaves out: nothing to read, and no block for it
                self._lanes_with_data = set()  # as the empty read it replaces did, so parked base lanes get read again
                await self.__wait_for_finish(_BUSY_BLOCK_MS / 1000)
                return
        # Buffered work behind a task in flight waits for its finish, which no XREADGROUP
        # notices: read without blocking, then wait for the finish. A blocked read is never
        # cancelled (that drops its connection). A finish since the dispatch phase looked counts
        # too (the last task may have ended during this phase's awaits): its wait returns at once.
        # Otherwise a short block while work is buffered (a retry coming due) or while only some
        # lanes are read (the others may hold work), the full one when nothing is.
        with self._futures_lock:
            busy = bool(self._active_futures) or self._finishes != self._finishes_seen
        wait_for_finish = bool(scheduler.pending_count) and busy
        results = await self._xreadgroup_grouped(
            streams,
            count=min(max(1, self.config.batch_size), per_stream),
            block_ms=(
                None if wait_for_finish
                else _BUSY_BLOCK_MS if scheduler.pending_count or short_read
                else self.config.block_ms
            ),
        )

        self._lanes_with_data = {
            stream.decode() if isinstance(stream, bytes) else str(stream)
            for stream, entries in (results or [])
            if entries
        }

        if not results:
            # A finish is activity, not idleness: only a wait that timed out counts toward the pending drain.
            if wait_for_finish and await self.__wait_for_finish(_BUSY_BLOCK_MS / 1000):
                return
            self._consecutive_empty_polls += 1
            if self._consecutive_empty_polls >= self._idle_threshold:
                await self._wait_out_backpressure()
                await self._drain_pending()
                self._consecutive_empty_polls = 0
            return

        self._consecutive_empty_polls = 0
        entries = [
            (stream_name, message_id, fields)
            for stream_name, messages in results
            for message_id, fields in messages
        ]
        parsed: list[StreamMessage | None] = []
        unparsed: set[int] = set()
        for position, (stream_name, message_id, fields) in enumerate(entries):
            try:
                parsed.append(await self._parse_message(message_id, fields, stream_name))
            except Exception as e:
                # Not the message (that parses to None): left pending for recovery, so the rest of the read goes on.
                error_class.log_failure(
                    self.logger, "message.parse_deferred", e, topic=stream_name, message_id=message_id
                )
                parsed.append(None)
                unparsed.add(position)
        settled = await self.__settle_connector_off(entries, parsed)
        handed_back = self.__precision_hand_backs(parsed, settled | unparsed)
        for position, (stream_name, message_id, fields) in enumerate(entries):
            if not self.running:
                return
            if position in settled or position in unparsed:
                continue
            if position in handed_back:
                if not await self.__hand_back_entry(stream_name, message_id, parsed[position], handed_back[position]):
                    self.__rebuffer_failed_hand_back(
                        stream_name, message_id, fields, parsed[position], handed_back[position]
                    )
                continue
            try:
                await self.__enqueue_parsed(
                    stream_name, message_id, fields, parsed[position]
                )
            except Exception as e:
                # The type only: a ValidationError's text quotes the payload's values. The entry stays pending and
                # is read again: a WARNING.
                self.logger.warning(
                    "Error enqueuing message %s for fair scheduling", message_id,
                    extra={"error_type": type(e).__name__},
                )

    def _heavy_free_key(self, consumer_name: str) -> str:
        return f"heavy_free:{self.config.group_id}:{consumer_name}"

    def __heavy_free_permits(self) -> int:
        """Heavy records this pod could start now: the fewer of its free heavy permits (the limit less those out and those
        already queued at the gate) and its free heavy parse slots, so a peer is not handed an entry that would only wait
        behind its parse slots."""
        governor = self.governor
        if governor is None:
            return 0
        gate = governor.gate(Pool.INDEX_HEAVY)
        permits = gate.limit - gate.in_use - self._heavy_gate_waiters()
        parse = governor.gate(Pool.HEAVY_PARSE)
        return max(0, min(permits, parse.limit - parse.in_use - parse.waiting))

    async def __publish_heavy_free(self) -> None:
        """Publish this pod's free heavy permits: at once after a heavy permit was taken or given back (a task was dispatched,
        admitted or finished), and at least every ``_HEAVY_FREE_HEARTBEAT_SECONDS`` so the key never expires on a quiet pod."""
        now = time.monotonic()
        free = self.__heavy_free_permits()
        last_free, last_at = self._heavy_free_published
        if free == last_free and not self._heavy_free_dirty and now - last_at < _HEAVY_FREE_HEARTBEAT_SECONDS:
            return
        self._heavy_free_dirty = False
        try:
            await self.redis.set(  # type: ignore[union-attr]
                self._heavy_free_key(self.consumer_name), free, ex=_HEAVY_FREE_TTL_SECONDS,
            )
            self._heavy_free_published = (free, now)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._heavy_free_dirty = True
            self.logger.debug("Could not publish the free heavy permits: %s", error_text(error))

    async def __peer_heavy_room(self) -> tuple[dict[str, int], dict[str, frozenset[str]]]:
        """Per other consumer in the group, the free heavy permits it published recently less the entries this pod has handed
        back against that report and not seen it take; and, per stream, the other consumers that read it. A consumer that is
        listed but has stopped (nothing published within the TTL), and this one, count for nothing. Never raises: unknown is
        no room.

        Readers are per stream because replicas may read different lane subsets (every one reads the base stream): a peer
        found through a stream it shares with this pod cannot take an entry handed back to a lane it does not read."""
        readers: dict[str, set[str]] = {}
        try:
            for topic in self.config.topics:
                for consumer in await self.redis.xinfo_consumers(topic, self.config.group_id) or []:  # type: ignore[union-attr]
                    raw = consumer.get("name", consumer.get(b"name"))
                    name = raw.decode() if isinstance(raw, bytes) else str(raw)
                    if name != self.consumer_name:
                        readers.setdefault(topic, set()).add(name)
            names = set().union(*readers.values())
            if not names:
                return {}, {}
            ordered = sorted(names)
            # One GET per peer, not MGET: on Redis Cluster the keys fall in different slots and MGET refuses them.
            values = await asyncio.gather(*(self.redis.get(self._heavy_free_key(name)) for name in ordered))  # type: ignore[union-attr]
            now = time.monotonic()
            room: dict[str, int] = {}
            for name, value in zip(ordered, values or [], strict=False):
                try:
                    free = max(0, int(value))
                except (TypeError, ValueError):
                    self._shed_sent.pop(name, None)
                    continue
                last_free, outstanding, at = self._shed_sent.get(name, (free, 0, now))
                if now - at > _HEAVY_SHED_OUTSTANDING_SECONDS:
                    outstanding = 0
                elif free < last_free:
                    outstanding = max(0, outstanding - (last_free - free))  # it started some of what was handed to it
                self._shed_sent[name] = (free, outstanding, at)
                if free - outstanding > 0:
                    room[name] = free - outstanding
            for name in set(self._shed_sent) - names:
                del self._shed_sent[name]
            return room, {topic: frozenset(peers) for topic, peers in readers.items()}
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.logger.debug("Could not read the peers' free heavy permits: %s", error_text(error))
            return {}, {}

    async def __shed_heavy_overflow(self) -> None:
        """Hand back buffered heavy entries this process cannot start, so a peer with free permits takes them.

        A held entry's ownership is refreshed for as long as it is held, so no peer's claim ever moves it, and
        a replica whose heavy pool is braked to a couple of permits buffers more heavy entries than it can start
        for as long as the ones running take (minutes, for a scanned document) while a peer sits idle.

        Every pod publishes its free heavy permits. A pod with every permit out hands back the buffered heavy
        entries that have waited ``_HEAVY_SHED_AFTER_SECONDS``, beyond the heavy limit less what it already
        has queued at the gate (so not-started heavy work held here never exceeds the limit), and no more than
        the permits its peers report free: a saturated fleet moves nothing. An entry is handed back at most
        ``_HEAVY_SHED_MAX_PER_ENTRY`` times, and keeps the time it first queued. No attempt is counted. Never raises.
        """
        scheduler, governor = self._scheduler, self.governor
        now = time.monotonic()
        if scheduler is None or governor is None or self.redis is None:
            return
        if now - self._last_heavy_shed < _HEAVY_SHED_EVERY_SECONDS:
            return
        self._last_heavy_shed = now
        if not scheduler.pending_count:
            return
        try:
            gate = governor.gate(Pool.INDEX_HEAVY)
            waiting = self._heavy_gate_waiters()
            if gate.in_use + waiting < gate.limit:
                return  # a permit is free and no spawned task is in line for it: what is buffered is about to run
            peers, readers = await self.__peer_heavy_room()
            room = sum(peers.values())
            if room <= 0:
                return  # nobody can take it
            allowed = max(0, gate.limit - waiting)
            kept = 0
            wall = time.time()
            left = dict(peers)
            # A hand-back is routed to the entry's own lane again (_retry_topic, the producer's router): only a peer that reads that
            # stream can take it, so each entry is charged to such a peer's report.
            target: dict[tuple[str, str], str] = {}

            def overflow(item: tuple[str, str, dict[str, str], StreamMessage, float]) -> bool:
                nonlocal kept
                _stream, _message_id, _fields, parsed, buffered_at = item
                if now - buffered_at < _HEAVY_SHED_AFTER_SECONDS:
                    return False
                if wiring.as_tier(concurrency.dispatch_tier(self, parsed)) is not ParseTier.HEAVY:
                    return False
                if _number(parsed.payload.get("_retry_not_before"), 0.0) > wall:
                    return False  # already waiting out a delay of its own
                if _number(parsed.payload.get("_heavy_sheds"), 0.0, bad=float(_HEAVY_SHED_MAX_PER_ENTRY)) >= _HEAVY_SHED_MAX_PER_ENTRY:
                    kept += 1
                    return False  # moved enough: this pod keeps it
                kept += 1
                if kept <= allowed:
                    return False
                peer = next((name for name in sorted(readers.get(_stream, ())) if left.get(name, 0) > 0), None)
                if peer is None:
                    return False  # no peer that reads this stream has room
                left[peer] -= 1
                target[(_stream, _message_id)] = peer
                return True

            removed = scheduler.purge(overflow)
            handed = 0
            charged: dict[str, int] = {}
            for stream_name, message_id, fields, parsed, _buffered_at in removed:
                self._held_entries.discard((stream_name, message_id))
                sheds = int(_number(parsed.payload.get("_heavy_sheds"), 0.0)) + 1

                def sent(entry: StreamMessage = parsed, count: int = sheds, peer: str = target[(stream_name, message_id)]) -> None:
                    charged[peer] = charged.get(peer, 0) + 1
                    entry.payload["_heavy_sheds"] = count  # a copy is out: the original, if its ack fails, counts it too

                if await self.__hand_back_entry(
                    stream_name, message_id, parsed, _HEAVY_SHED_DELAY_SECONDS, precision=False,
                    extra={"_heavy_sheds": sheds}, on_published=sent,
                ):
                    handed += 1
                else:
                    self.__rebuffer_failed_hand_back(stream_name, message_id, fields, parsed, _HEAVY_SHED_DELAY_SECONDS)
            for name, taken in charged.items():  # count what went out against the report it was sized from
                last_free, outstanding, _at = self._shed_sent[name]
                self._shed_sent[name] = (last_free, outstanding + taken, time.monotonic())
            if removed:
                self.logger.info(
                    "Handed back %d of %d buffered heavy entries this process cannot start (heavy permits %d/%d, peers' free permits %d); "
                    "another replica may take them",
                    handed, len(removed), gate.in_use, gate.limit, room,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.warning("Could not hand back buffered heavy entries; they stay buffered", exc_info=True)

    @staticmethod
    def _enqueued_ms(message_id: str, payload: Mapping[str, Any]) -> float:
        """When the event first queued: carried across hand-backs, else the stream id's own time."""
        carried = payload.get("_first_enqueued_ms")
        try:
            if carried:
                return float(carried)
            return float(str(message_id).split("-", 1)[0])
        except (TypeError, ValueError):
            return time.time() * 1000.0

    def _queue_age_warn_seconds(self) -> float:
        raw = os.getenv("INDEXING_QUEUE_AGE_WARN_SECONDS")
        try:
            value = float(raw) if raw else _QUEUE_AGE_WARN_SECONDS
            if value > 0:
                return value
        except ValueError:
            pass
        if not self._queue_age_bad_env_warned:
            self._queue_age_bad_env_warned = True
            self.logger.warning(
                "INDEXING_QUEUE_AGE_WARN_SECONDS=%r is not a positive number; using %.0f", raw, _QUEUE_AGE_WARN_SECONDS,
            )
        return _QUEUE_AGE_WARN_SECONDS

    async def __left_by_stopped_owner(self, stream: str, owner: str) -> list[tuple[str, dict[str, Any]]]:
        """The first entries a stopped consumer left pending on ``stream``, with their payloads, for the queue age.

        Read-only: nothing is claimed and no delivery is counted. An entry touched within ``stopped_consumer_after_ms`` is left
        out, as the reclaim refuses it, and so is one whose body was trimmed: nothing of it is left to run. Two commands
        whatever the list's length, each bounded by ``_QUEUE_AGE_PENDING_SCAN``: an entry far behind the head, in the pending
        list or in the stream (where other consumers' entries count towards the bound), is not seen.
        """
        listed = await self.redis.xpending_range(  # type: ignore[union-attr]
            stream, self.config.group_id, min="-", max="+", count=_QUEUE_AGE_PENDING_SCAN, consumername=owner,
        )
        bound = self.stopped_consumer_after_ms()
        ids = [_text(entry["message_id"]) for entry in listed or [] if int(entry["time_since_delivered"]) >= bound]
        if not ids:
            return []
        wanted = set(ids)
        # The range also holds other consumers' entries, and finished ones not trimmed yet.
        entries = await self.redis.xrange(stream, min=ids[0], max=ids[-1], count=_QUEUE_AGE_PENDING_SCAN)  # type: ignore[union-attr]
        return [(_text(entry_id), _payload_of(fields)) for entry_id, fields in entries if _text(entry_id) in wanted]

    async def __refresh_queue_age(self) -> None:
        """Read, at most every ``_QUEUE_AGE_REFRESH_SECONDS``, how long the oldest event that has not started has waited.

        Not started means published and either unread by the group, held in this process's buffer, queued at
        the index gate, waiting for its record, or left pending by a consumer that stopped (it has to start again, and waits for
        room to be reclaimed); an event that is running is not counted, and one handed back keeps the time it first
        queued. A lane with none is absent. Over ``INDEXING_QUEUE_AGE_WARN_SECONDS`` (300) it logs one WARNING
        (``indexing.queue_age_high``) a minute; ``oldest_in_retry_delay=yes`` says that event waits for its own next
        attempt, not for room. ``oldest_waits_in`` says where that event is: ``unread`` (in the stream, not delivered to
        the group), ``buffered`` (in this process's scheduler), ``dispatched`` (its task has not been admitted at the index
        gate), ``parked`` (delivered, no room in the buffer), ``record_wait`` (its record is held by another run or
        has older events waiting) or ``stopped_consumer`` (pending under a consumer that stopped, not reclaimed yet). Never raises.
        """
        now = time.monotonic()
        if self.redis is None or now - self._queue_age_read_at < _QUEUE_AGE_REFRESH_SECONDS:
            return
        self._queue_age_read_at = now
        try:
            wall_ms = time.time() * 1000.0
            ages: dict[str, float] = {}
            places: dict[str, str] = {}  # where each lane's oldest event waits
            retrying: set[str] = set()  # lanes whose oldest event waits out a retry delay of its own

            def note(lane: str, place: str, enqueued_ms: float, not_before: object = None) -> None:
                age = max(0.0, (wall_ms - enqueued_ms) / 1000.0)
                if lane in ages and age <= ages[lane]:
                    return
                ages[lane] = age
                places[lane] = place
                if _number(not_before, 0.0) * 1000.0 > wall_ms:
                    retrying.add(lane)
                else:
                    retrying.discard(lane)

            scheduler = self._scheduler
            if scheduler is not None and scheduler.pending_count:
                def look(item: tuple[str, str, dict[str, str], StreamMessage, float]) -> bool:
                    note(item[0], "buffered", self._enqueued_ms(item[1], item[3].payload), item[3].payload.get("_retry_not_before"))
                    return False

                scheduler.purge(look)  # removes nothing: it only visits each buffered entry
            for (stream, message_id), carried in tuple(self._dispatched.items()):
                note(
                    stream, "dispatched", carried if carried else self._enqueued_ms(message_id, {}),
                    self._dispatched_not_before.get((stream, message_id)),
                )
            for parked in tuple(self._deferred_entries):  # delivered, not started: parked for want of room in its lane
                payload = parked[3].payload if parked[3] is not None else {}
                note(parked[0], "parked", self._enqueued_ms(parked[1], payload), payload.get("_retry_not_before"))
            with self._in_flight_lock:  # delivered, not started: waiting for its record (its dispatch tracking ended with the refusal)
                record_waits = [(stream, wait.enqueued_ms) for (stream, _id), wait in self._record_waits.items() if not wait.running]
            for stream, enqueued_ms in record_waits:
                note(stream, "record_wait", enqueued_ms)
            for stream in self.config.topics:
                info = next(
                    (g for g in await self.redis.xinfo_groups(stream) if _text(g.get("name", g.get(b"name"))) == self.config.group_id),
                    None,
                )
                if info is None:
                    continue
                last = _text(info.get("last-delivered-id", info.get(b"last-delivered-id")) or "0-0")
                for entry_id, fields in await self.redis.xrange(stream, min=f"({last}", max="+", count=_QUEUE_AGE_UNREAD_SCAN):
                    payload = _payload_of(fields)
                    note(stream, "unread", self._enqueued_ms(_text(entry_id), payload), payload.get("_retry_not_before"))
                for owner, pending in await self.__stopped_owners(stream):
                    if pending == 0:
                        continue
                    for message_id, payload in await self.__left_by_stopped_owner(stream, owner):
                        note(stream, "stopped_consumer", self._enqueued_ms(message_id, payload), payload.get("_retry_not_before"))
            self._queue_age_by_lane = ages
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.logger.debug("Could not read the queue age: %s", error_text(error))
            return
        if not ages:
            return
        lane, oldest = max(ages.items(), key=lambda item: item[1])
        threshold = self._queue_age_warn_seconds()
        if oldest >= threshold and now - self._queue_age_warned_at >= _QUEUE_AGE_WARN_EVERY_SECONDS:
            self._queue_age_warned_at = now
            self.logger.warning(
                "indexing.queue_age_high | lane=%s oldest_not_started_s=%.0f threshold_s=%.0f heavy_waiters=%d lanes_waiting=%d "
                "oldest_in_retry_delay=%s oldest_waits_in=%s",
                lane, oldest, threshold, self._heavy_gate_waiters(), len(ages), "yes" if lane in retrying else "no", places[lane],
            )

    def queue_age(self) -> dict[str, Any]:
        """The last-read age of the oldest event that has not started, overall and per lane (seconds). Does not block."""
        lanes = dict(self._queue_age_by_lane)
        return {"oldest_not_started_s": max(lanes.values()) if lanes else 0.0, "lanes": lanes}

    def __precision_hand_backs(self, parsed: list[StreamMessage | None], skip: set[int] | frozenset[int]) -> dict[int, float]:
        """Entries that would write vectors of the wrong precision, with how long to wait before they come back.

        Run after the connector-off filter, so a turned-off connector's events are settled, not handed back.
        """
        if self.precision_filter is None:
            return {}
        considered = [None if position in skip else message for position, message in enumerate(parsed)]
        try:
            return dict(self.precision_filter.hand_back(considered))
        except Exception:
            self.logger.warning("Could not check this read against the embedding precision; it takes the normal path", exc_info=True)
            return {}

    def __precision_delay(self, parsed: StreamMessage | None) -> float | None:
        """How long one message waits if the precision check hands it back now, else None. Never raises."""
        if self.precision_filter is None or parsed is None:
            return None
        try:
            return self.precision_filter.hand_back([parsed]).get(0)
        except Exception:
            self.logger.warning("Could not check a message against the embedding precision; it takes the normal path", exc_info=True)
            return None

    async def __hand_back_entry(
        self, stream_name: str, message_id: str, message: StreamMessage | None, delay: float, *,
        precision: bool = True, extra: dict[str, Any] | None = None, on_published: Callable[[], None] | None = None,
    ) -> bool:
        """Re-queue one entry with no attempt counted, then acknowledge it. A failed publish leaves it pending for recovery.

        The copy carries the time the event first queued (``_first_enqueued_ms``), so its age survives the hand-back.
        Returns whether the entry was handed back. A publish that succeeded and an acknowledgement that did not leaves
        the original pending as well: it runs again, which is safe, because delivery here is at-least-once (a crash
        between a finished handler and its acknowledgement redelivers it the same way) and a second run of a record
        event serialises on ``record:<id>`` (the ``lease.record`` step) and skips a record already indexed from the same
        bytes (``events.py`` ``_is_same_bytes_update`` / the COMPLETED checks).
        """
        if message is None or self.redis is None:
            return False
        stable_id = str(message.payload.get("_retry_tracking_id") or f"{stream_name}-{message_id}")
        carried: dict[str, Any] = dict(counted(message.payload)) if precision else {}
        carried.update(extra or {})
        carried["_first_enqueued_ms"] = self._enqueued_ms(message_id, message.payload)
        try:
            await self._requeue_message(
                stream_name, message, stable_id, retry_count=0, delay_s=delay, extra_payload=carried,
            )
        except Exception:
            self.logger.warning("Could not hand back %s; it stays pending", message_id, exc_info=True)
            return False
        if on_published is not None:
            on_published()
        try:
            await self.redis.xack(stream_name, self.config.group_id, message_id)  # type: ignore[union-attr]
        except Exception:
            self.logger.warning(
                "Handed back %s but could not acknowledge the original; it may run twice (a second run is safe)",
                message_id, exc_info=True,
            )
            return False
        return True

    async def __hand_back_fifo_read(self, stream_name: str, message_id: str, fields: dict[str, str]) -> bool:
        """The no-scheduler loop's read-time check; True when the entry was handed back.

        A failed hand-back takes the normal path instead of staying pending: the event runs now rather
        than after the next pending scan, the write-time precision check still stops a mismatched write,
        and the handler's own retry covers a failed run.
        """
        if self.precision_filter is None:
            return False
        parsed = await self._parse_message(message_id, fields, stream_name)
        delay = self.__precision_delay(parsed)
        if delay is None or parsed is None:
            return False
        return await self.__hand_back_entry(stream_name, message_id, parsed, delay)

    def __rebuffer_failed_hand_back(
        self,
        stream_name: str,
        message_id: str,
        fields: dict[str, str],
        parsed: StreamMessage | None,
        delay: float,
    ) -> None:
        """Keep an entry whose hand-back failed: back in the buffer, not before ``delay``, still pending.

        It is offered again at dispatch, where the precision check hands it back or lets it through. Not
        buffered when a hand-back never started (no message, no connection): there is nothing to wait for.
        """
        if parsed is None or self.redis is None or self._scheduler is None:
            return
        parsed.payload["_retry_not_before"] = time.time() + delay
        if self.__try_enqueue(stream_name, message_id, fields, parsed):
            return
        # No room: parked, and re-offered at the top of the next read iteration, as an entry that found
        # the buffer full.
        self._held_entries.add((stream_name, message_id))
        self._deferred_entries.append(
            (stream_name, message_id, fields, parsed, self.key_extractor.extract(parsed), time.monotonic())
        )

    async def __settle_connector_off(
        self,
        entries: list[tuple[str, str, dict[str, str]]],
        parsed: list[StreamMessage | None],
    ) -> frozenset[int]:
        """Acknowledge the entries of turned-off or removed connectors that the
        filter settled, before any of them takes buffer room or a dispatch slot.

        Positions of entries whose ack failed are not returned, so they take the
        normal path, where the handler skips them as it always did.
        """
        if self.connector_off_filter is None or self.redis is None:
            return frozenset()
        # A record already being processed here is left to its handler.
        considered = [
            None
            if message is None
            or self._is_record_in_flight(str(message.payload.get("recordId") or ""))
            else message
            for message in parsed
        ]
        result = await settle_connector_off(
            self.connector_off_filter, considered, self.logger
        )
        if not result.settled:
            return frozenset()
        by_stream: dict[str, list[int]] = {}
        for position in sorted(result.settled):
            by_stream.setdefault(entries[position][0], []).append(position)
        acked: set[int] = set()
        for stream_name, positions in by_stream.items():
            try:
                await self.redis.xack(  # type: ignore[union-attr]
                    stream_name,
                    self.config.group_id,
                    *[entries[p][1] for p in positions],
                )
            except Exception as e:
                self.logger.warning(
                    "Could not acknowledge %d settled event(s) of turned-off "
                    "connectors on %s; they take the normal path: %s",
                    len(positions),
                    stream_name,
                    error_text(e),
                )
                continue
            acked.update(positions)
        settled = [parsed[p] for p in sorted(acked)]
        for message in settled:
            tracking_id = message.payload.get("_retry_tracking_id") if message else None
            if tracking_id:
                await self._clear_retry_tracking(str(tracking_id))
        if settled:
            platform_events.emit("indexing.connector_off.settled", broker="redis", count=len(settled))
            self.logger.info(
                "Acknowledged %d queued event(s) of turned-off or removed "
                "connectors without indexing them: %s",
                len(settled),
                describe_connector_off(settled),
            )
        return frozenset(acked)

    async def __dispatch_phase(self) -> None:
        """Dispatch fairly-scheduled entries while pipeline capacity and
        downstream health allow, then hand control back to the read phase."""
        scheduler = self._scheduler
        if scheduler is None:
            return
        # Before the first look at capacity, so a finish from here on wakes the next wait.
        self._finished.clear()
        with self._futures_lock:
            self._finishes_seen = self._finishes
        budget = self._dispatch_budget()
        held = concurrency.held_pools(self)

        def can_dispatch(
            item: tuple[str, str, dict[str, str], StreamMessage, float],
        ) -> bool:
            _stream_name, message_id, _fields, parsed, _buffered_at = item
            # A tier at its ceiling, or a record whose downstream asked for a
            # pause, is passed over, not waited on: DRR skips the leaf without
            # charging it and moves to the entity's other tier or the next entity.
            return (
                not self._is_in_flight(message_id, _stream_name)
                and budget.allows(concurrency.dispatch_tier(self, parsed))
                and not concurrency.held_downstream(self, parsed, held)
            )

        while self.running:
            # Re-checked inside the loop, not just once per iteration in
            # _consume_loop: a dispatch pass can start many records, and a
            # downstream 429 arriving part-way through must stop (or, for a
            # service one tier calls, hold) the rest of them rather than being
            # honoured only on the next poll. Mirrors the Kafka dispatch phase.
            budget = self._dispatch_budget()
            held = concurrency.held_pools(self)
            if (
                budget.blocked
                or self.downstream_read_pause() > 0.0
                or concurrency.index_gates_saturated(self)
            ):
                break

            # Rebuilt for every record: each dispatch changes one connector's
            # count in flight, and may empty its queue.
            plan = self._slot_share_plan(can_dispatch)
            dispatched = scheduler.dequeue(
                can_dispatch=can_dispatch,
                key_allowed=plan.allows if plan is not None else None,
            )
            if dispatched is None:
                break

            key, (stream_name, message_id, fields, parsed, _buffered_at) = dispatched
            # Ownership passes to the in-flight set from here.
            self._held_entries.discard((stream_name, message_id))
            # The verdict may have turned since this entry was buffered: hand it back now, before a handler
            # starts and downloads anything. A publish that fails puts the entry back in the buffer, to be
            # handed back again after a delay: recovery from the pending list does not run while fresh
            # traffic keeps arriving, or while peer consumers share the group.
            hand_back_delay = self.__precision_delay(parsed)
            if hand_back_delay is not None:
                if not await self.__hand_back_entry(stream_name, message_id, parsed, hand_back_delay):
                    self.__rebuffer_failed_hand_back(stream_name, message_id, fields, parsed, hand_back_delay)
                continue
            platform_events.emit("indexing.record.dispatched", broker="redis", org_id=key[0] if key else "unknown")
            try:
                await self._start_processing_task(
                    stream_name, message_id, fields, parsed, slot_key=key
                )
            except Exception as e:
                self.logger.error(
                    "Error dispatching message %s: %s", message_id, error_text(e)
                )

    async def _consume_loop(self) -> None:
        """Main consumption loop with idle-based pending drain.

        New messages are processed first. When no new messages arrive for
        several consecutive polls (idle), pending messages from the PEL
        are processed (retry of failed messages).
        """
        try:
            self.logger.info("Starting Redis Streams consumer loop")
            # Initial drain on startup
            await self._wait_out_backpressure()
            await self._drain_pending()
            failures = LoopFailures(self.logger)
            while self.running:
                try:
                    # Both loops, ahead of any wait: producers route to assigned lanes whether or not this consumer schedules
                    # fairly, so a lane opened after start is looked for every interval, before any wait for backpressure.
                    await self.__read_new_lanes()
                    await self._wait_out_backpressure()

                    if self._scheduler is not None:
                        await self.__refresh_held_ownership()
                        await self.__read_phase()
                        await self.__dispatch_phase()
                        self.__publish_scheduler_metrics()
                        continue

                    # First, so a consumer held back by full gates still keeps
                    # its running entries fresh and is not taken for stopped.
                    await self.__refresh_held_ownership()
                    await self.__refresh_queue_age()
                    await self.__retry_unhanded_when_due()
                    # Before the look at capacity: nothing awaits between here and the wait below, so any finish
                    # from now on ends that wait, and one from an earlier turn cannot.
                    self._finished.clear()
                    budget = self._dispatch_budget()
                    # Saturation matters as much as queue depth: with both
                    # index pools full and nothing queued behind them, the
                    # waiter count reads zero while the node cannot start a
                    # single further record. Claiming more entries then only
                    # grows this consumer's PEL.
                    saturated = concurrency.index_gates_saturated(self)
                    if not self.__fifo_admission_open(budget=budget, saturated=saturated):
                        self._backpressure_active = True
                        if self._backpressure_episode.engaged():
                            self.__log_backpressure(budget.describe(), saturated=saturated)
                        await self.__wait_for_finish(_BACKPRESSURE_WAIT_SECONDS)
                        continue
                    self._backpressure_active = False
                    if self._backpressure_episode.cleared(time.monotonic()):
                        self.logger.info(
                            "Backpressure cleared: %s; consumer group %s", budget.describe(), self.config.group_id
                        )

                    await self.__recover_while_reading()
                    await self.__reclaim_while_reading()
                    budget = self._dispatch_budget()
                    if budget.remaining <= 0:
                        continue
                    # COUNT is per stream: an entry read past the budget is neither started nor kept, and its
                    # recovery later starts it behind newer entries of its stream.
                    room = budget.remaining
                    streams = dict.fromkeys(self.__lanes_for_room(list(self.config.topics), room), ">")
                    full_read = len(streams) == len(self.config.topics)
                    results = await self._xreadgroup_grouped(
                        streams,
                        count=min(max(1, self.config.batch_size), max(1, room // max(1, len(streams)))),
                        # A short read must not wait out block_ms on an empty lane while the others hold work.
                        block_ms=self.config.block_ms if full_read else _BUSY_BLOCK_MS,
                    )

                    if not results:
                        # Only a read of every stream finding nothing is idleness; an empty short read saw some lanes.
                        if not full_read:
                            # Room comes back only as tasks finish: wait for one rather than poll the lanes again.
                            await self.__wait_for_finish(_BACKPRESSURE_WAIT_SECONDS)
                            continue
                        self._consecutive_empty_polls += 1
                        if self._consecutive_empty_polls >= self._idle_threshold:
                            # Idle: process pending messages. Re-check backpressure
                            # immediately before draining — it may have engaged
                            # during the xreadgroup block/idle wait above, and
                            # draining would otherwise resubmit recovered
                            # messages to an already-saturated downstream service.
                            await self._wait_out_backpressure()
                            await self._drain_pending()
                            self._consecutive_empty_polls = 0
                        continue

                    # Reset idle counter when new messages arrive
                    self._consecutive_empty_polls = 0

                    for stream_name, messages in results:
                        for message_id, fields in messages:
                            # No budget check here: the read fit the budget at its look, and an entry left
                            # unstarted would be recovered later, behind newer entries of its stream.
                            if not self.running:
                                break
                            try:
                                self.logger.debug(
                                    "Received message: stream=%s, id=%s",
                                    stream_name,
                                    message_id,
                                )
                                # A vector-writing event under a precision mismatch goes back before a
                                # handler downloads or parses anything. If that publish fails it takes the
                                # normal path, where the write-time check stops a mismatched write.
                                if await self.__hand_back_fifo_read(stream_name, message_id, fields):
                                    continue
                                await self._start_processing_task(
                                    stream_name, message_id, fields
                                )
                            except Exception as e:
                                # The entry stays pending and is recovered later.
                                log_failure(self.logger, "consumer.message_failed", e, level=logging.WARNING,
                                            stream=stream_name, message_id=message_id)
                                continue

                except asyncio.CancelledError:
                    self.logger.info("Redis Streams consumer task cancelled")
                    break
                except Exception as e:
                    failures.failed(e, retry_in_s=1)
                    if self.running:
                        await asyncio.sleep(1)

        except Exception as e:
            log_failure(self.logger, "consumer.loop_stopped", e, level=logging.ERROR)
        finally:
            active_count = self._get_active_task_count()
            self.logger.info(
                "Consume loop exited. Active tasks remaining: %d", active_count
            )

    async def _parse_message(
        self, message_id: str, fields: dict[str, str], stream_name: str
    ) -> StreamMessage | None:
        """Parse a Redis stream entry into a ``StreamMessage``.

        Returns ``None`` for any unparseable ("poison") entry — missing value
        field, malformed or undecodable JSON, a rejected envelope, non-object
        payload, or a payload that fails
        ``StreamMessage`` validation. Such entries can never become valid on
        retry, so the caller drops them (see ``_process_message_wrapper``).
        """
        with log_fields(topic=stream_name, message_id=message_id):
            if _MESSAGE_VALUE_FIELD not in fields:
                self.logger.debug(
                    "Message %s has no value field (likely init message); treating as unparseable",
                    message_id,
                )
                return None

            try:
                value_str = fields[_MESSAGE_VALUE_FIELD]
                # Offloaded above a size threshold: a connector can emit a record
                # whose whole body rides in the envelope, and parsing it inline
                # blocks every other in-flight record on this one worker loop.
                raw = await offload_if_large(decode_message, value_str)
                # The entry id's time is the server's own at XADD: an event of envelope.WAIT_TOLERANT_EVENT_TYPES signed
                # inside the signature age of it is not stale for having waited behind a backlog since
                # (envelope.fresh_when_accepted).
                entry_ms = broker_events.stream_entry_ms(message_id)
                return await open_stream_message(
                    stream_name, raw, StreamMessage, accepted_at=entry_ms / 1000.0 if entry_ms else None,
                )
            except EnvelopeRejected as e:
                self.logger.error("Envelope rejected for %s on %s: %s", message_id, stream_name, e.describe())
                # The caller acknowledges what this answers None for. A failure to keep it raises: the entry is read again.
                await dead_letters.keep_value(
                    stream_name, self.config.group_id, message_id, value_str, reason="envelope_rejected", attempts=1,
                )
                await keep_stale_delete(self.disposition_sink, stream_name, raw, e)
            except (json.JSONDecodeError, ValidationError, TypeError) as e:
                # The type only: a ValidationError's text quotes the payload's values. The cause names nesting or a
                # too-long number behind a JSONDecodeError (decode_json).
                self.logger.error(
                    "Failed to parse message %s as StreamMessage", message_id,
                    extra={"error_type": type(e.__cause__ or e).__name__, "size_bytes": len(value_str)},
                )
                return None

    async def _start_processing_task(
        self,
        stream_name: str,
        message_id: str,
        fields: dict[str, str],
        parsed_message: "StreamMessage | None" = None,
        slot_key: FairnessKey | None = None,
    ) -> None:
        if not self.worker_loop:
            self.logger.error("Worker loop not initialized, cannot process message")
            return
        if not self.running:
            return

        self._mark_in_flight(message_id, stream_name)
        slot_share = self._slot_share
        if slot_share is not None and slot_key is not None:
            # Counted against the connector's share from dispatch until the
            # task ends, including any wait at the gate: a record queued for
            # a slot is as good as holding one, because the gate admits in
            # arrival order. Until it is admitted it also marks the connector
            # as waiting, since it may be held up before the gate.
            slot_share.started(
                (stream_name, message_id), slot_key, self._slot_pool_of(slot_key)
            )
        # Everything from the mark to the hand-off is guarded, not just the
        # scheduling call. `__already_held` reads an id in the in-flight set as
        # this consumer's live work, so a stranded id makes the read and
        # dispatch phases skip that entry forever and keeps the recovery scan
        # from ever reclaiming or dead-lettering it. The record it carries
        # would then never be indexed, with nothing logged to say so.
        waiter_token: "concurrency.GateWaiterToken | None" = None
        processing_coro = None
        try:
            if parsed_message is None:
                # The broker-order path spawns from raw fields; the tier has to
                # be known before the token exists. The wrapper reuses this parse.
                parsed_message = await self._parse_message(message_id, fields, stream_name)
            waiter_token = concurrency.GateWaiterToken(
                self,
                concurrency.dispatch_tier(self, parsed_message),
                parsed_message,
            )
            self._heavy_free_dirty = True  # a task queued at the gate: one permit fewer to offer
            self._dispatched[(stream_name, message_id)] = self._enqueued_ms(message_id, parsed_message.payload if parsed_message else {})
            not_before = self.__retry_not_before(parsed_message) if parsed_message is not None else None
            if not_before is not None:
                self._dispatched_not_before[(stream_name, message_id)] = not_before
            processing_coro = self._process_message_wrapper(
                stream_name,
                message_id,
                dict(fields),
                waiter_token,
                parsed_message,
            )
            future = asyncio.run_coroutine_threadsafe(
                processing_coro,
                self.worker_loop,
            )
        except BaseException:
            self._dispatched.pop((stream_name, message_id), None)
            self._dispatched_not_before.pop((stream_name, message_id), None)
            if processing_coro is not None:
                processing_coro.close()
            self._unmark_in_flight(message_id, stream_name)
            if slot_share is not None:
                slot_share.finished((stream_name, message_id))
            if waiter_token is not None:
                waiter_token.release()
            raise
        with self._futures_lock:
            self._active_futures.add(future)

        def on_future_done(f: Future[bool]) -> None:
            self._heavy_free_dirty = True  # a permit is back
            self._dispatched.pop((stream_name, message_id), None)
            self._dispatched_not_before.pop((stream_name, message_id), None)
            self._unmark_in_flight(message_id, stream_name)
            if slot_share is not None:
                slot_share.finished((stream_name, message_id))
            waiter_token.release()
            with self._futures_lock:
                self._active_futures.discard(f)
                self._finishes += 1
            main_loop = self.main_loop
            if main_loop is not None and not main_loop.is_closed():
                with contextlib.suppress(RuntimeError):  # closed between the check and the call
                    main_loop.call_soon_threadsafe(self._finished.set)
            try:
                _ = f.result()
            except FuturesCancelledError:
                # Shutdown cancelled the task. The entry was never ACKed, so it
                # stays in the PEL and is redelivered — this is a normal
                # outcome, not the unhandled-exception case below.
                self.logger.info(
                    "Processing task for %s was cancelled; entry left for "
                    "redelivery",
                    message_id,
                )
            except Exception as exc:
                # A broker error already written (index.requeue_failed, index.commit_failed) drops to DEBUG here,
                # and stays without the text that line left out.
                already = logged_level(exc) is not None
                log_failure(
                    self.logger, "index.task_failed", exc, include_error_text=not already and not quotes_content(exc),
                    level=logging.WARNING if already else None,
                )

        future.add_done_callback(on_future_done)

    async def __wait_for_finish(self, timeout: float) -> bool:
        """Wait until a dispatched task ends, at most ``timeout`` seconds; False when none did.
        Either loop clears the event before it looks at capacity, so no finish after that look is missed. A
        finish is a hint, not a freed place: the budget frees when the next waiter is admitted, which can come
        after the wake, so the caller looks again and may wait again, ``timeout`` bounding any miss."""
        try:
            await asyncio.wait_for(self._finished.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return False
        return True

    async def _run_on_main_loop(self, coro: Any) -> Any:
        """Run a coroutine on the main loop (safe when called from the worker loop)."""
        return await concurrency.bridge_to_main_loop(self, coro, _MAIN_LOOP_OP_TIMEOUT)

    def _log_distributed_error(self, operation: str, error: Exception) -> None:
        concurrency.log_distributed_error(self, operation, error)

    async def _acquire_distributed_slot(
        self,
        pool: str,
        owner: str,
        limit: int,
        deadline_seconds: float | None = None,
        *,
        leases: DistributedLeaseSet | None = None,
    ) -> bool:
        """Try to acquire a distributed lease; see consumer_concurrency for semantics.

        Passing ``leases`` is how a lease gets recorded: the helper adds it
        only when Redis granted it, so a fail-open admission is never
        registered as one this owner holds.
        """
        return await concurrency.acquire_distributed_slot(
            self, pool, owner, limit, deadline_seconds, leases=leases
        )

    async def _release_distributed_slot(self, pool: str, owner: str) -> None:
        await concurrency.release_distributed_slot(self, pool, owner)

    async def _clear_retry_tracking(self, message_id: str) -> None:
        await concurrency.clear_retry_tracking(self, message_id)

    async def _get_retry_count(self, message_id: str) -> int:
        return await concurrency.get_retry_count(self, message_id)

    async def _increment_retry_and_check(
        self, message_id: str
    ) -> tuple[int, bool]:
        return await concurrency.increment_retry_and_check(self, message_id)

    async def _ack_message(self, stream_name: str, message_id: str) -> None:
        """Acknowledge ``message_id`` so it leaves the consumer group's PEL.

        Processing runs on the worker loop, but ``self.redis`` is bound to the
        main loop where it was created — so the XACK is scheduled there and
        awaited via ``wrap_future`` so the worker loop is never blocked.
        """
        if not self.redis or not self.main_loop or not self.main_loop.is_running():
            raise RedisAcknowledgementError(
                f"Cannot acknowledge {message_id}: Redis main loop is unavailable"
            )

        try:
            await self._run_on_main_loop(
                self.redis.xack(  # type: ignore
                    stream_name,
                    self.config.group_id,
                    message_id,
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise RedisAcknowledgementError(
                f"Could not acknowledge {message_id}; entry remains retryable"
            ) from exc

    async def _pending_message_is_owned(
        self,
        stream_name: str,
        message_id: str,
    ) -> bool:
        if not self.redis or not self.main_loop or not self.main_loop.is_running():
            raise RuntimeError(
                f"Cannot validate pending ownership for {message_id}"
            )

        details = await self._run_on_main_loop(
            self.redis.xpending_range(  # type: ignore
                stream_name,
                self.config.group_id,
                min=message_id,
                max=message_id,
                count=1,
            )
        )
        for detail in details:
            raw_message_id = detail.get(
                "message_id",
                detail.get(b"message_id"),
            )
            raw_consumer = detail.get("consumer", detail.get(b"consumer"))
            pending_id = (
                raw_message_id.decode()
                if isinstance(raw_message_id, bytes)
                else str(raw_message_id)
            )
            owner = (
                raw_consumer.decode()
                if isinstance(raw_consumer, bytes)
                else str(raw_consumer)
            )
            if pending_id == message_id:
                return owner == self.consumer_name
        return False

    def _get_stable_message_id(self, message_id: str, parsed_message: StreamMessage | None = None) -> str:
        """Get a stable message ID for retry tracking.
        
        Uses _retry_tracking_id from payload if present (for re-queued messages),
        otherwise uses the current message ID.
        
        Args:
            message_id: The current Redis Streams message ID
            parsed_message: The parsed StreamMessage (if available)
            
        Returns:
            Stable message ID for retry tracking
        """
        if parsed_message and "_retry_tracking_id" in parsed_message.payload:
            return str(parsed_message.payload["_retry_tracking_id"])

        return message_id

    async def _send_in_org(self, message: StreamMessage, topic: str, event_type: str, payload: dict) -> None:
        """Re-publish under the message's own org so a retry is signed like the original (the handler's bind is gone by now)."""
        with bind_optional(ctx_of(message)):
            await self.producer.send_event(topic=topic, event_type=event_type, payload=payload)

    async def _requeue_message(
        self,
        stream_name: str,
        message: StreamMessage,
        stable_message_id: str,
        retry_count: int = 1,
        delay_s: float | None = None,
        parse_enqueued_at_ms: int | None = None,
        extra_payload: dict | None = None,
        *,
        drop_outage: bool = False,
    ) -> None:
        """Re-publish a failed message for retry.

        A lane stream's message goes back to its topic, so the producer's
        router places it: the same lane for a connector that has not moved,
        and the new one for a connector that has, so nothing new reaches a
        lane after its move is fenced. A retry was never ordered against the
        rest of its lane anyway. Any other stream gets it back as it was.

        The message goes to the end of the queue. Stamps an exponential-backoff
        "not before" timestamp (see __delay_if_retry_not_ready) so a downed
        downstream service gets time to recover instead of the message being
        immediately re-picked-up and re-failed in a tight loop. The original
        message is acknowledged.
        
        Preserves the stable message ID in the payload for retry tracking.
        
        Args:
            stream_name: Stream the message was read from
            message: The message to re-queue
            stable_message_id: Stable ID for retry tracking (preserved across re-queues)
            retry_count: Number of prior failures, used to compute backoff delay
            delay_s: Hold it this long instead (a paused dependency's wait)
        """
        if not self.producer:
            raise RuntimeError("No producer available for re-queue")

        payload = dict(message.payload)
        # An outage's start survives every hand-back made before a parse returned (an admission wait, a precision flip: none of them says
        # the dependency answered, and each must not restart its bound). It is dropped by a counted failure, and by a hand-back after a
        # parse returned (``drop_outage``), unless that hand-back is itself an outage's (``extra_payload`` sets it again).
        if retry_count > 0 or drop_outage:
            for outage_field in OUTAGE_FIELDS:
                payload.pop(outage_field, None)
        payload.update(extra_payload or {})
        payload["_retry_tracking_id"] = stable_message_id
        backoff = delay_s if delay_s is not None else compute_retry_backoff_seconds(retry_count)
        payload["_retry_not_before"] = time.time() + backoff
        if parse_enqueued_at_ms:
            # PARSE_ADMISSION=classes: when it first queued, kept across hand-backs so aging survives them.
            payload.setdefault("parseEnqueuedAtMs", parse_enqueued_at_ms)

        # The handler's context is reset by now, and the send runs on the
        # main loop under its own: re-bind the message's so the retry
        # keeps its request id and org.
        await self._run_on_main_loop(
            run_in_context(
                context_from_envelope(
                    {"requestId": message.requestId, "orgId": message.orgId}
                ),
                self._send_in_org(
                    message, self._retry_topic(stream_name), message.eventType, payload
                ),
            )
        )

    @staticmethod
    def _retry_topic(stream_name: str) -> str:
        base = _LANE_SUFFIX.sub("", stream_name)
        if base != stream_name and base in messaging_env.fair_scheduling_laned_topics:
            return base
        return stream_name

    async def _delay_if_retry_not_ready(
        self, parsed_message: StreamMessage, message_id: str
    ) -> bool:
        """Sleep out the remaining backoff window for a re-queued message.

        Called before any semaphore is acquired (see _process_message_wrapper),
        so the wait ties up only a pending-task slot, not a parsing/indexing
        concurrency slot, while a downstream outage clears.

        Sleeps in small increments and re-checks ``self.running`` between
        them, so a shutdown request interrupts the wait quickly instead of
        holding this future for up to the full ~300s backoff.

        Returns False if the consumer is shutting down and the wait was
        abandoned early (caller should not process/ack the message — it
        stays in the PEL and will be redelivered).
        """
        not_before = parsed_message.payload.get("_retry_not_before")
        if not not_before:
            return True
        try:
            remaining = float(not_before) - time.time()
        except (TypeError, ValueError):
            return True
        if remaining <= 0:
            return True

        self.logger.debug(
            "Delaying re-queued message %s for %.1fs before processing",
            message_id,
            remaining,
        )
        while remaining > 0:
            if not self.running:
                self.logger.info(
                    "Consumer stopping, abandoning delayed retry for %s "
                    "(left un-acked, will be redelivered)",
                    message_id,
                )
                return False
            await asyncio.sleep(min(_DELAY_POLL_INTERVAL_SECONDS, remaining))
            remaining -= _DELAY_POLL_INTERVAL_SECONDS
        return True

    async def _process_message_wrapper(
        self,
        stream_name: str,
        message_id: str,
        fields: dict[str, str],
        waiter_token: "concurrency.GateWaiterToken | None" = None,
        parsed_message: "StreamMessage | None" = None,
    ) -> bool:
        """Process a message with its root, org and ids bound for the whole run, so the lines
        after the handler (re-queue, dead-letter, index.end) carry them too."""
        with self._record_tasks.track(), log_fields(topic=stream_name, message_id=message_id):
            # Reuses the caller's parse when the read/dispatch split (or PEL
            # recovery) already did it -- avoids a second full json.loads (and,
            # above the offload threshold, a second thread hop) on the same
            # envelope.
            if parsed_message is None:
                parsed_message = await self._parse_message(message_id, fields, stream_name)
            with bound_message(parsed_message):
                return await self._process_bound_message(
                    stream_name, message_id, fields, waiter_token, parsed_message
                )

    async def _process_bound_message(
        self,
        stream_name: str,
        message_id: str,
        fields: dict[str, str],
        waiter_token: "concurrency.GateWaiterToken | None",
        parsed_message: "StreamMessage | None",
    ) -> bool:
        """Process a message under bounded pipeline and parsing concurrency.

        Semaphore lifecycle:
        - indexing_semaphore: outer active-pipeline gate, held from handler
          entry through INDEXING_COMPLETE
        - parsing_semaphore: nested parse gate, acquired on START_PARSING and
          released on PARSING_COMPLETE

        The outer gate is acquired before the handler so up to
        MAX_CONCURRENT_INDEXING records can be IN_PROGRESS. Parsing slots are
        acquired only after the handler requests them, so already-parsed
        records can keep progressing through extraction/vectordb while new
        ones wait for a free parse slot.

        Error classification is based purely on exception type:
        - TERMINAL: ACK immediately (parsing errors, validation errors)
        - TRANSIENT: Don't ACK, let PEL retry
        """
        record_claim_held = False
        record_lease_id: str | None = None  # set once this task holds the record's lease; the handler task runs in its scope
        suspect_held = False
        attempt_token = ""
        attempt_started = False
        abandoned = False
        parsing_held = False
        indexing_held = False
        indexing_complete = False
        shutting_down = False
        parse_returned = False  # the parse answered: an outage that preceded it is over
        acked = False
        parse_lease_pool = "parsing"
        index_lease_pool = "indexing"
        parsing_admission: concurrency.Admission | None = None
        memory_admission: concurrency.Admission | None = None
        download_admission: concurrency.Admission | None = None
        index_admission: concurrency.Admission | None = None
        distributed_leases = concurrency.new_lease_set(self)
        lease_handle: Any | None = None
        renewal_task: asyncio.Future[bool] | None = None
        lease_owner = f"{self.consumer_name}:{message_id}:{uuid.uuid4().hex}"

        if self.governor is None and (
            self.indexing_semaphore is None or self.parsing_semaphore is None
        ):
            self.logger.error("Concurrency gates not initialized for %s", message_id)
            return False

        # Parsed (and, for re-queued messages, any backoff waited out) before
        # acquiring the parsing semaphore, so a retry waiting for a downed
        # service to recover only occupies a pending-task slot (counted
        # against backpressure), never a parsing/indexing concurrency slot.
        if parsed_message is None:
            self.logger.warning(
                "Unparseable message %s from stream %s (%d byte payload); "
                "acknowledging without retry",
                message_id,
                stream_name,
                len(fields.get(_MESSAGE_VALUE_FIELD, "") or ""),
            )
            await notify_abandoned(
                self.disposition_sink,
                self.logger,
                None,
                reason=f"unparseable envelope on {stream_name}",
                attempts=1,
            )
            try:
                await self._ack_message(stream_name, message_id)
            except RedisAcknowledgementError as exc:
                self.logger.warning("%s", error_text(exc))
                return False
            await self._clear_retry_tracking(message_id)
            return False

        stable_message_id = self._get_stable_message_id(message_id, parsed_message)
        record_lock_id = concurrency.work_key(parsed_message.payload, stable_message_id)
        record_pool = f"record:{record_lock_id}"

        if not await self._delay_if_retry_not_ready(parsed_message, message_id):
            return False

        # Verify PEL ownership unconditionally (only needs self.redis, not the
        # distributed concurrency manager) — an XAUTOCLAIMed message can still
        # be concurrently processed by whichever consumer held it before if we
        # only check this when distributed concurrency is enabled.
        try:
            owned = await self._pending_message_is_owned(stream_name, message_id)
        except Exception as exc:
            self.logger.warning(
                "Could not check pending ownership of %s (%r); left pending "
                "for retry",
                message_id,
                exc,
            )
            return False
        if not owned:
            self.logger.debug(
                "Skipping %s because its pending entry was ACKed or "
                "transferred to another consumer",
                message_id,
            )
            return False

        # Claimed after the backoff wait and the ownership check, so a message
        # that is only sleeping or is not ours never holds one. Held by another
        # delivery here, the entry stays pending and waits for that one's release.
        if not self._claim_record_or_wait(record_lock_id, stream_name, message_id):
            return False
        record_claim_held = True

        # Route the active-pipeline permit by tier, from the record event's own
        # extension/mimeType. The permit is held for the record's whole
        # lifetime — including the wait for a parse slot — so a single shared
        # budget would let a queue of Docling PDFs hold every permit while
        # light records that finish in seconds never get admitted at all.
        # Resolved once here, then passed down: with a MAX_CONCURRENT_INDEXING
        # too small to split, the light tier is collapsed away and every
        # record routes to heavy (see effective_index_tier). The gate, the
        # lease limit and the lease pool name all have to agree on that.
        index_tier = concurrency.dispatch_tier(self, parsed_message)
        class_ctx = concurrency.class_context(self, parsed_message.payload)  # None unless PARSE_ADMISSION=classes
        index_lease_pool = concurrency.admission_lease_pool(self, index_tier)
        # Set where an exit is neither a success nor a failure; the
        # index.end falls back to indexing_complete/shutting_down.
        outcome: str | None = None
        timeline, timeline_token = timing.begin_record(
            parsed_message.payload.get("recordId"),
            parsed_message.eventType,
            index_tier.value,
            connector=parsed_message.payload.get("connectorName"),
            broker="redis",
            topic=stream_name,
            published_at_ms=broker_events.stream_entry_ms(message_id),
            not_before=parsed_message.payload.get("_retry_not_before"),
        )
        timeline.note(**late_fields(parsed_message))

        async def release_own_record_lease() -> None:
            # Before telling the sink: our own record lease reads as a live holder, which keeps it from failing a record
            # left IN_PROGRESS, and the stale scan then hands that record out again with a fresh budget, for ever.
            if distributed_leases.discard(record_pool) is not None:
                await self._release_distributed_slot(record_pool, lease_owner)

        async def give_up(reason: str, attempts: int, user_reason: str | None = None) -> None:
            nonlocal acked, abandoned
            await release_own_record_lease()
            try:
                await self._abandon_message(
                    stream_name,
                    message_id,
                    stable_message_id,
                    parsed_message,
                    reason=reason,
                    attempts=attempts,
                    ack=lambda: self._ack_message(stream_name, message_id),
                    user_reason=user_reason,
                )
            except RedisAcknowledgementError:
                # Left pending, its count intact: the next delivery decides again (noted for index.end).
                return
            acked = abandoned = True

        try:
            # Taken before any permit, so suspects queue here without holding
            # one; one that will be given up on below does not need it.
            suspect_score = await concurrency.unfinished_score(self, record_lock_id)
            if 0 < suspect_score < concurrency.UNFINISHED_LIMIT:
                self._suspects_waiting += 1
                try:
                    await self._suspects.acquire()
                finally:
                    self._suspects_waiting -= 1
                suspect_held = True

            # The active-pipeline bound. Without this outer permit, parsed
            # records can accumulate while waiting for an indexing permit and
            # every one can remain IN_PROGRESS in the DB.
            index_admission = await concurrency.at_gate(
                waiter_token, concurrency.acquire_index_slot(self, index_tier, **concurrency.class_kwargs(class_ctx))
            )
            indexing_held = True
            timeline.admit(index_admission.permit)  # the record's identity at the gate, landed when it sends its first embedding batch
            if self._slot_share is not None:
                self._slot_share.admitted((stream_name, message_id))
            if waiter_token is not None:
                waiter_token.admit()
            self._heavy_free_dirty = True  # the permit is taken
            self._dispatched.pop((stream_name, message_id), None)  # running now, no longer waiting to start
            self._dispatched_not_before.pop((stream_name, message_id), None)

            if self.concurrency_manager is not None:
                # Taken only once the local permit is held: stale-record
                # recovery reads this lease as proof of active processing, so
                # a task still queued on the gate must not own one.
                with timing.stage("lease.index"):
                    index_lease_held = await concurrency.in_phase(
                        self,
                        concurrency.PHASE_LEASE,
                        index_tier,
                        parsed_message,
                        self._acquire_distributed_slot(
                            index_lease_pool,
                            lease_owner,
                            concurrency.index_ceiling(self, index_tier),
                            leases=distributed_leases,
                        ),
                        pool=index_lease_pool,
                    )
                if not index_lease_held:
                    # Capacity leases only give up when self.running flips.
                    outcome = "stopped"
                    return False
                lease_handle, renewal_task = concurrency.start_lease_guard(
                    self, lease_owner
                )

                with timing.stage("lease.record"):
                    record_lease_held = await self._acquire_distributed_slot(
                        record_pool,
                        lease_owner,
                        1,
                        deadline_seconds=messaging_env.record_lease_wait_seconds,
                        leases=distributed_leases,
                    )
                if not record_lease_held:
                    outcome = "contended" if self.running else "stopped"
                    if self.running:
                        # Left pending, waiting with a growing delay: the holder
                        # is in another process, so no release reaches this one.
                        self._wait_for_record_lease(record_lock_id, stream_name, message_id, parsed_message.payload)
                    return False

                # From here the handler task runs as the holder of the record's lease: writes it makes through the pipeline's
                # ``RecordLeases`` for this record run under it instead of waiting for it (see ``run_holding_record_lease``).
                record_lease_id = str(record_lock_id)

                parsed_message.payload["_processing_started_at"] = int(time.time() * 1000)

            # The record is ours: whatever wait brought this entry here is over.
            self._end_record_wait(stream_name, message_id)
            stamp_delivery_id(parsed_message.payload, stable_message_id, parsed_message.org_ctx)

            # Counted only now that the record is ours: a crash while it waited
            # for a permit or for its lease was not its doing.
            # What a crash charges it is settled when the next process meets the attempt: by who this process was running
            # when it died, not by who was running when this record started.
            attempt_token = concurrency.new_attempt_token()
            unfinished = await concurrency.start_charged_attempt(self, record_lock_id, attempt_token)
            attempt_started = True
            if unfinished >= concurrency.UNFINISHED_LIMIT:
                timing.note(reason="unfinished_attempts")
                # Before this attempt was counted: the unfinished attempts the record really had, not the score divided into units.
                earlier = max(1, await concurrency.unfinished_attempts(self, record_lock_id) - 1)
                await give_up(
                    f"{earlier} earlier attempts never finished; it is likely "
                    "taking the indexing service down",
                    earlier,
                )
                return False

            # Check current retry count to predict if this will be the final attempt on failure
            current_retry_count = await self._get_retry_count(stable_message_id)
            timing.note(attempt=current_retry_count + 1)

            will_be_final_on_failure = (
                not self.retry_manager or
                current_retry_count >= messaging_env.max_delivery_attempts - 1
            )

            parsed_message.is_final_failure = will_be_final_on_failure

            if self.message_handler:
                record_kind = concurrency.record_parse_kind(parsed_message.payload)
                processing_timeout = messaging_env.record_processing_timeout_for(
                    parsed_message.payload.get("extension"),
                    parsed_message.payload.get("mimeType"),
                )

                progress = new_progress()
                begin_progress(progress)

                processing_budget: record_budget.RecordBudget | None = None

                async def consume_handler_events() -> None:
                    nonlocal download_admission, memory_admission, parsing_held, indexing_held, indexing_complete, shutting_down, parse_returned, parsing_admission, parse_lease_pool, class_ctx, processing_budget
                    event_gen = self.message_handler(parsed_message)
                    try:
                        async with (
                            asyncio.timeout(processing_timeout) as budget,
                            record_budget.armed(budget, processing_timeout) as armed,
                        ):
                            processing_budget = armed
                            progress.attach(budget)
                            async for event in event_gen:
                                if event.event == IndexingEvent.PARSING_COMPLETE:
                                    parse_returned = True  # the dependency answered: an outage that preceded it is over
                                if (
                                    event.event == IndexingEvent.START_DOWNLOAD
                                    and memory_admission is None
                                    and download_admission is None
                                ):
                                    # Before the download: a record waiting
                                    # for memory, or behind the heavy records
                                    # already holding content for a parse
                                    # slot, must not hold its own.
                                    async with concurrency.parse_admission_wait(
                                        self, budget, message_id
                                    ) as wait:
                                        # Place first: a record waiting for memory
                                        # must not hold what a place holder needs,
                                        # nor the reverse (one cycle, both time out).
                                        download_admission = await concurrency.in_phase(
                                            self,
                                            concurrency.PHASE_DOWNLOAD,
                                            index_tier,
                                            parsed_message,
                                            concurrency.acquire_download_slot(
                                                self, index_tier, timeout=wait.remaining(),
                                                **concurrency.class_kwargs(
                                                    class_ctx, size_bytes=event.data.size_bytes if event.data else None
                                                ),
                                            ),
                                        )
                                        memory_admission = await concurrency.reserve_record_memory(
                                            self,
                                            index_tier,
                                            event.data.size_bytes if event.data else None,
                                            timeout=wait.remaining(),
                                            kind=record_kind,
                                            shape=concurrency.record_shape(parsed_message.payload, event.data, "download"),
                                            **concurrency.class_kwargs(class_ctx),
                                        )
                                elif (
                                    event.event == IndexingEvent.START_PARSING
                                    and not parsing_held
                                ):
                                    parse_tier = event.data.tier if event.data else None
                                    timeline.mark(timing.PARSE_REQUESTED)
                                    parse_lease_pool = concurrency.admission_parse_lease_pool(self, parse_tier)
                                    # Node-local gate first, cluster lease
                                    # second. The gate is an asyncio Event and
                                    # costs nothing to queue on, so it absorbs
                                    # the wait; only records it has already
                                    # admitted go on to contend for the Redis
                                    # lease. Taking the lease first put the
                                    # whole queue on Redis instead, each waiter
                                    # re-polling on a timer — which is how a
                                    # backlog turned into a Redis outage.
                                    async with concurrency.parse_admission_wait(
                                        self, budget, message_id
                                    ) as wait:
                                        await concurrency.wait_out_held_service(
                                            self, parse_tier, parsed_message, wait, scoped=self._scheduler is not None
                                        )
                                        size_bytes = event.data.size_bytes if event.data else None
                                        # The size and what the inspection found are known now: the index permit
                                        # moves to its class in place.
                                        if class_ctx is not None and event.data is not None:
                                            class_ctx = class_ctx.inspected(event.data.pages, scanned=event.data.scanned, cells=event.data.cells)
                                        concurrency.reclass_index_slot(index_admission, class_ctx, size_bytes)
                                        download_admission = await concurrency.reclass_download_slot(
                                            download_admission, class_ctx, size_bytes, wait.remaining()
                                        )
                                        memory_admission = await concurrency.reserve_record_memory(
                                            self, parse_tier, size_bytes,
                                            timeout=wait.remaining(), downloaded=True,
                                            current=memory_admission, kind=record_kind,
                                            shape=concurrency.record_shape(parsed_message.payload, event.data, "parse"),
                                            **concurrency.class_kwargs(class_ctx),
                                        )
                                        parsing_admission = await concurrency.in_phase(
                                            self,
                                            concurrency.PHASE_PARSE,
                                            parse_tier,
                                            parsed_message,
                                            concurrency.acquire_parsing_slot(
                                                self,
                                                parse_tier,
                                                size_bytes,
                                                timeout=wait.remaining(),
                                                kind=record_kind,
                                                reserved_bytes=memory_admission.cost if memory_admission else 0,
                                                **concurrency.class_kwargs(class_ctx),
                                            ),
                                        )
                                        # Set before the lease attempt so the
                                        # wrapper's finally hands this permit
                                        # back on every exit path below.
                                        parsing_held = True
                                        lease_held = (
                                            self.concurrency_manager is None
                                            or await concurrency.in_phase(
                                                self,
                                                concurrency.PHASE_LEASE,
                                                parse_tier,
                                                parsed_message,
                                                self._acquire_distributed_slot(
                                                    parse_lease_pool,
                                                    lease_owner,
                                                    concurrency.parse_ceiling(self, parse_tier),
                                                    deadline_seconds=wait.remaining(),
                                                    leases=distributed_leases,
                                                ),
                                                pool=parse_lease_pool,
                                            )
                                        )
                                        if not lease_held and self.running:
                                            raise wait.timed_out(parse_lease_pool)
                                    if not lease_held:
                                        # A capacity lease only gives up when
                                        # self.running flips (it fails open on
                                        # error), so this is a clean shutdown —
                                        # abort without raising rather than
                                        # burning a retry attempt.
                                        shutting_down = True
                                        return
                                    timeline.mark(timing.PARSE_ADMITTED)
                                    # The permit and lease now account for the content.
                                    concurrency.release_admission(download_admission)
                                elif (
                                    event.event == IndexingEvent.PARSING_COMPLETE
                                    and parsing_held
                                ):
                                    timeline.mark(timing.PARSED)
                                    distributed_leases.discard(parse_lease_pool)
                                    await self._release_distributed_slot(
                                        parse_lease_pool, lease_owner
                                    )
                                    concurrency.release_admission(parsing_admission)
                                    parsing_admission = None
                                    parsing_held = False
                                elif (
                                    event.event == IndexingEvent.INDEXING_COMPLETE
                                    and indexing_held
                                ):
                                    distributed_leases.discard(index_lease_pool)
                                    await self._release_distributed_slot(
                                        index_lease_pool, lease_owner
                                    )
                                    concurrency.release_admission(index_admission)
                                    concurrency.release_admission(memory_admission)
                                    concurrency.release_admission(download_admission)
                                    indexing_held = False
                                    indexing_complete = True
                                    break
                        # The record is done once INDEXING_COMPLETE is out; the
                        # handler's bookkeeping after it (releasing queued copies)
                        # must not fail a finished record on the processing deadline.
                        await concurrency.finish_after_indexing_complete(event_gen)
                    finally:
                        # Closing delivers GeneratorExit so the handler's own
                        # cleanup (reverting IN_PROGRESS) runs on every exit,
                        # including cancellation while parked on a slot. It sits
                        # outside the timeout so a deadline passing mid-cleanup
                        # cannot cut that cleanup short, orphan inner generators
                        # (their GC finalizer then runs in another Context and
                        # ContextVar.reset fails), or turn the real error into a
                        # TimeoutError.
                        await event_gen.aclose()

                handler_task: asyncio.Task[None] | None = None
                try:
                    handler_task = asyncio.create_task(
                        run_holding_record_lease(record_lease_id, consume_handler_events)
                    )
                    if renewal_task is not None:
                        done, _pending = await asyncio.wait(
                            {handler_task, renewal_task},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if handler_task not in done:
                            # The shared renewer marked this owner's leases
                            # lost; the rest of the fleet may already have
                            # reassigned the record, so stop rather than keep
                            # working under a lease we no longer hold.
                            handler_task.cancel()
                            await asyncio.gather(handler_task, return_exceptions=True)
                            raise concurrency.lease_guard_error(lease_handle)
                    await handler_task
                except TimeoutError:
                    if processing_budget is not None and processing_budget.timeout.expired():
                        timing.note(timeout_s=processing_budget.seconds)
                    elif indexing_complete:  # the bookkeeping after INDEXING_COMPLETE ran out of its own time, not the record's budget
                        timing.note(phase="after_indexing_complete")
                    await concurrency.requeue_after_productive_cut(
                        self, progress, lease_handle, message_id
                    )
                    raise
                finally:
                    if handler_task is not None and not handler_task.done():
                        handler_task.cancel()
                        await asyncio.gather(
                            handler_task,
                            return_exceptions=True,
                        )
                    if renewal_task is not None:
                        renewal_task.cancel()
                        await asyncio.gather(renewal_task, return_exceptions=True)
                        renewal_task = None
                    end_progress()

                if shutting_down:
                    # Consumer stopped while waiting for the parsing slot:
                    # leave the entry un-acked (PEL redelivers it) instead of
                    # raising into the retry-count-incrementing exception path.
                    self.logger.debug(
                        "Consumer stopping, abandoning %s without ack", message_id
                    )
                    return False
                if not indexing_complete:
                    raise RuntimeError(
                        f"Handler ended without INDEXING_COMPLETE for {message_id}"
                    )
                await self._ack_message(stream_name, message_id)
                acked = True
                await self._clear_retry_tracking(stable_message_id)
            else:
                self.logger.error("No message handler available for %s", message_id)
                return False

            return True

        except asyncio.CancelledError:
            # A BaseException, so the recovery below cannot see it: no failure
            # is counted, nothing is re-queued and nothing is ACKed. That is the
            # correct outcome — the entry stays in the PEL and is redelivered —
            # but it has to be visible, and it has to name the record, because
            # the handler has already written a status on the way out: index.end says it.
            timing.note(reason="cancelled")
            raise
        except RedisAcknowledgementError as e:
            timing.note(disposition="retry", reason="ack_failed", exc=e)
            return False
        except concurrency.RequeueWithoutAttempt as e:
            # Queue time, not a failure (a parse-slot wait that ran out, or a stage
            # whose dependency is paused): hand the message back with no attempt
            # counted, so it cannot be dead-lettered for waiting.
            outcome = "requeued"
            timing.note(code=type(e).__name__, pool=getattr(e, "pool", None), end_level=e.log_level)
            if parsed_message is not None:
                if not e.counts_toward_backstop:
                    # A clean run that found a dependency down, not a crash loop: its
                    # growing delay bounds how often it returns while the outage lasts.
                    if not e.keeps_delivery_count:
                        with timing.cancel_noted():
                            await concurrency.clear_delivery_count(self, stable_message_id)
                else:
                    # Each re-queue is a fresh stream entry with a failure count of
                    # zero; only this counter stops it coming back for ever.
                    with timing.cancel_noted():
                        cycles, backstop_tripped = await concurrency.record_delivery(
                            self, stable_message_id
                        )
                    if backstop_tripped:
                        timing.note(reason="backstop")
                        await give_up(
                            concurrency.backstop_give_up_reason(e, cycles, messaging_env.redis_max_deliveries),
                            cycles,
                            user_reason=getattr(e, "give_up_user_reason", None),
                        )
                        return False
                try:
                    with timing.cancel_noted():
                        await self._requeue_message(
                            stream_name, parsed_message, stable_message_id, retry_count=0, delay_s=e.delay_s,
                            **concurrency.first_admission_kwargs(e), drop_outage=parse_returned,
                        )
                        await self._ack_message(stream_name, message_id)
                        acked = True
                except Exception as requeue_error:
                    # Stays in the PEL.
                    step = _requeue_step(requeue_error)
                    timing.note(disposition="retry", reason=step)
                    log_failure(self.logger, f"index.{step}", requeue_error, level=logging.WARNING, include_error_text=False)
            return False
        except concurrency.RecordNeedsMoreMemory as e:
            # No retry could fit it: the record ends with the reason (its size and the limit), not a bare error name.
            timing.note(reason="needs_more_memory", exc=e)
            outcome = "failed"
            await give_up(str(e), 1, user_reason=e.refusal.reason())
            return False
        except Exception as e:
            if acked:
                # The record succeeded and is committed: a separate failure, not the record's.
                log_failure(
                    self.logger, "index.post_ack_failed", e,
                    level=logging.WARNING, include_error_text=not quotes_content(e),
                )
                await self._clear_retry_tracking(stable_message_id)
                return True

            timing.note(exc=e)  # index.end writes it once, after the decision below
            if indexing_complete:
                outcome = "failed"  # the handler raised after INDEXING_COMPLETE: a failed ack later does not make it a success
            concurrency.report_memory_incident_if_applicable(self, message_id, e)

            # Classify the exception to determine if we should retry
            error_type = MessageErrorClassifier.classify_by_exception(e)

            if error_type == MessageErrorType.TERMINAL:
                # Update is_final_failure for terminal errors
                if parsed_message:
                    parsed_message.is_final_failure = True
                timing.note(reason="terminal")
                await release_own_record_lease()
                # Terminal error: ACK immediately to skip this message. Route
                # it through the sink too — the handler usually wrote FAILED on
                # its way out, in which case this is a no-op, but an error
                # raised before it ever ran (a malformed envelope, a missing
                # orgId) leaves no trace at all otherwise.
                await self._abandon_message(
                    stream_name,
                    message_id,
                    stable_message_id,
                    parsed_message,
                    reason=f"terminal error: {type(e).__name__}",
                    attempts=1,
                    ack=lambda: self._ack_message(stream_name, message_id),
                )
                acked = True
            elif self.retry_manager is not None and parsed_message:
                try:
                    failure_count, should_dead_letter = (
                        await self._increment_retry_and_check(stable_message_id)
                    )
                except Exception as count_error:
                    timing.note(disposition="retry", reason="count_failed")  # left pending for retry
                    log_failure(
                        self.logger, "index.count_failed", count_error, level=logging.WARNING, include_error_text=False,
                    )
                    return False
                if should_dead_letter:
                    timing.note(reason="attempts_exhausted", attempt=failure_count)
                    await release_own_record_lease()
                    await self._abandon_message(
                        stream_name,
                        message_id,
                        stable_message_id,
                        parsed_message,
                        reason=(
                            f"{failure_count} transient failures "
                            f"(max {messaging_env.max_delivery_attempts}), "
                            f"last was {type(e).__name__}"
                        ),
                        attempts=failure_count,
                        ack=lambda: self._ack_message(stream_name, message_id),
                    )
                    acked = True
                else:
                    # RE-QUEUE: Publish back to same stream for retry, then ACK
                    try:
                        await self._requeue_message(
                            stream_name, parsed_message, stable_message_id, retry_count=failure_count
                        )
                        await self._ack_message(stream_name, message_id)
                        acked = True
                        timing.note(disposition="retry", attempt=failure_count)
                    except Exception as requeue_error:
                        # Stays in the PEL.
                        step = _requeue_step(requeue_error)
                        timing.note(disposition="retry", reason=step, attempt=failure_count)
                        log_failure(
                            self.logger, f"index.{step}", requeue_error, level=logging.WARNING, include_error_text=False,
                        )
            else:
                # Transient error: don't ACK, let PEL retry (fallback for no retry manager or unparseable)
                timing.note(disposition="retry", reason="no_retry_tracker")

            return False
        finally:
            # First, and deliberately: this is a plain set discard with no
            # await, so unlike everything below it cannot be skipped by a
            # cancellation landing inside this block. A stranded claim would
            # block every later delivery of the record for the life of the
            # process.
            if record_claim_held:
                self._release_record(record_lock_id, (stream_name, message_id))
            if suspect_held:
                self._suspects.release()
            concurrency.release_admission(memory_admission)
            concurrency.release_admission(download_admission)
            try:
                if renewal_task is not None:
                    renewal_task.cancel()
                    await asyncio.gather(renewal_task, return_exceptions=True)
                # Before the releases below, not after: every one of them awaits,
                # so a cancellation landing in this block would skip the
                # unregister and leave the renewer refreshing this owner's leases
                # forever. Unregistering first means the worst case is a lease
                # that outlives the record until its TTL expires, which is what
                # the TTL is for.
                if self.lease_renewer is not None:
                    self.lease_renewer.unregister(lease_owner)
                # Any exit this process lives through finishes the attempt; only
                # a crash leaves it counted.
                if attempt_started:
                    await concurrency.finish_charged_attempt(
                        self, record_lock_id, settled=indexing_complete or abandoned, token=attempt_token
                    )
                # Leases lost to the renewal deadline are gone from Redis
                # already; releasing them is doomed traffic against a Redis that
                # is still failing, and it arrives from every record at once.
                release_leases = not (
                    lease_handle is not None and getattr(lease_handle, "lost_to_deadline", False)
                )
                if not release_leases:
                    self.logger.debug(
                        "Skipping distributed lease release for %s: leases expired with the renewal deadline",
                        lease_owner,
                    )
                if parsing_held:
                    if distributed_leases.discard(parse_lease_pool) is not None and release_leases:
                        await self._release_distributed_slot(parse_lease_pool, lease_owner)
                    concurrency.release_admission(parsing_admission)
                    parsing_admission = None
                if indexing_held:
                    if distributed_leases.discard(index_lease_pool) is not None and release_leases:
                        await self._release_distributed_slot(index_lease_pool, lease_owner)
                    concurrency.release_admission(index_admission)

                for pool, owner in distributed_leases.snapshot():
                    distributed_leases.discard(pool)
                    if release_leases:
                        await self._release_distributed_slot(pool, owner)
            finally:
                # After the releases, so slow cleanup counts toward the hold;
                # in a finally, so a release that raises or is cancelled
                # still writes index.end.
                timeline.mark(timing.RELEASED)
                timing.end_record(
                    timeline,
                    timeline_token,
                    outcome=outcome or (
                        "ok" if indexing_complete else ("stopped" if shutting_down else "failed")
                    ),
                    logger=self.logger,
                )
