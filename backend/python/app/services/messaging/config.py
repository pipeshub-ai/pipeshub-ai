import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, JsonValue, PrivateAttr, field_validator

from app.config import file_types
from app.services.resource_governor.models import ParseTier
from app.utils.env_config import env_choice as _env_choice
from app.utils.env_config import env_int as _env_int
from app.utils.env_config import env_seconds as _env_seconds


class MessageBrokerType(str, Enum):
    """Supported message broker backends."""

    KAFKA = "kafka"
    REDIS = "redis"
    POSTGRES = "postgres"


class ConsumerType(str, Enum):
    """Consumer type variants."""

    SIMPLE = "simple"
    INDEXING = "indexing"


class Topic(str, Enum):
    """Well-known messaging topics."""

    RECORD_EVENTS = "record-events"
    # Record names, published by connectors so a record is findable by name before it is indexed.
    RECORD_TITLE_EVENTS = "record-title-events"
    RECORD_EVENTS_PRIORITY = "record-events-priority"
    CODE_GRAPH_EVENTS = "code-graph-events"
    ENTITY_EVENTS = "entity-events"
    AI_CONFIG_EVENTS = "ai-config-events"
    SYNC_EVENTS = "sync-events"
    HEALTH_CHECK = "health-check"
    NOTIFICATION = "notification"
    AGENT_RUN_EVENTS = "agent-run-events"
    CONTROL_PLANE_EVENTS = "control-plane-events"
    # Wake-ups of the memory projector: ``{"orgId", "partitionKey"}`` only; the projector reads what changed itself.
    MEMORY_INDEX_EVENTS = "memory-index-events"


REQUIRED_TOPICS: list[str] = [t.value for t in Topic]

# Legacy static fallbacks for MAX_CONCURRENT_PARSING/INDEXING, used only when
# no ResourceGovernor is configured (see MessagingEnvConfig.max_concurrent_*
# below). Production sizing comes from the governor's resolved ceilings.
_LEGACY_DEFAULT_MAX_CONCURRENT_PARSING = 5
_LEGACY_DEFAULT_MAX_CONCURRENT_INDEXING = 7


class IndexingEvent(str, Enum):
    """Events emitted during the indexing pipeline."""

    # Handler is about to download a record of known size; its memory is
    # reserved first, so a record waiting for memory holds no content.
    START_DOWNLOAD = "start_download"
    # PARSE_ADMISSION=classes: a heavy-format record is inspected (page count, text layer) on the inspect
    # pool before it asks for its parse slot; the START_PARSING that follows carries what was found.
    START_INSPECT = "start_inspect"
    # Handler has written IN_PROGRESS and needs the nested parse slot.
    START_PARSING = "start_parsing"
    PARSING_COMPLETE = "parsing_complete"
    INDEXING_COMPLETE = "indexing_complete"
    DOCLING_FAILED = "docling_failed"


# ---------------------------------------------------------------------------
# Message models
# ---------------------------------------------------------------------------


class StreamMessage(BaseModel):
    """Incoming message envelope consumed by handlers."""

    eventType: str
    payload: dict[str, JsonValue]
    timestamp: int | None = None
    # Trace id propagated from the producer; optional so legacy messages parse.
    requestId: str | None = None
    # Org propagated from the producer for log attribution only (unsigned; never an authority).
    orgId: str | None = None
    # Verified (or fallback) org of the message; set by the consumer's envelope wrapper, never serialised.
    org_ctx: Any = Field(default=None, exclude=True)
    # Its age, when the message is past the envelope's signature age and runs anyway because the broker took it in
    # time (envelope.fresh_when_accepted), a consumer opened it in time before, or shadow mode refuses nothing; set by the
    # consumer's envelope wrapper, never serialised.
    late_seconds: float | None = Field(default=None, exclude=True)
    is_final_failure: bool | None = None  # Set by consumer: True = will commit/dead-letter, False = will retry
    # Set by the record handler's wrapper, for the sink: the consumers hand it only a reason text. Private, so no
    # sender can set it.
    _superseded: bool = PrivateAttr(default=False)

    def mark_superseded(self, *, superseded: bool) -> None:
        """How the run that just ended went. A retried message can be this same object, so every ended run says."""
        self._superseded = superseded

    @property
    def superseded(self) -> bool:
        return self._superseded

    @field_validator("payload")
    @classmethod
    def _read_extension(cls, payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
        # A Google Docs, Sheets or Slides record stores no extension, and every broker, tier, timeout and reader
        # after this point picks by the payload's: it gets the export's, as a record stored before carried.
        mime = payload.get("mimeType")
        if isinstance(mime, str):
            extension = payload.get("extension")
            read = file_types.read_extension(mime, extension if isinstance(extension, str) else None)
            if read != extension and read is not None:
                payload["extension"] = read
        return payload


class PipelineEventData(BaseModel):
    """Data yielded alongside a pipeline event."""

    record_id: str | None = None
    record_name: str | None = None
    count: int | None = None
    # Set by the handler when yielding START_PARSING (it already knows
    # extension/mime/content length at that point) so the consumer can route
    # to the right resource_governor pool instead of re-deriving format from
    # the payload.
    tier: ParseTier | None = None
    size_bytes: int | None = None
    # Inspected facts (PARSE_ADMISSION=classes), carried by START_PARSING; None when nothing was inspected.
    pages: int | None = None
    scanned: bool | None = None
    cells: int | None = None
    # What shapes the record's memory reservation (shape_estimate): the reader that parses it (START_DOWNLOAD:
    # the gate's; START_PARSING: the dispatch's), whether its body is a spool file, and the whole-file density
    # counted over it (None for a binary reader, an unscanned file, or a scan that failed: ``scan_reason``).
    reader: str | None = None
    spooled: bool = False
    density: float | None = None
    scan_reason: str | None = None


class PipelineEvent(BaseModel):
    """Event yielded by the indexing pipeline handler."""

    event: IndexingEvent
    data: PipelineEventData | None = None


# ---------------------------------------------------------------------------
# Handler type aliases
# ---------------------------------------------------------------------------

# True: done or skipped. False: deliver again later. Raise on failure: the consumer classifies it terminal or transient.
MessageHandler = Callable[[StreamMessage], Awaitable[bool]]
IndexingMessageHandler = Callable[[StreamMessage], AsyncGenerator[PipelineEvent, None]]


# ---------------------------------------------------------------------------
# Environment-driven configuration
# ---------------------------------------------------------------------------


class MessagingEnvConfig:
    """Reads messaging-related environment variables lazily.

    Each property reads ``os.getenv`` on every access so that tests can
    patch ``os.environ`` between calls without stale cached values.
    """

    @property
    def message_broker_type(self) -> MessageBrokerType:
        raw = os.getenv("MESSAGE_BROKER", MessageBrokerType.REDIS.value).lower()
        try:
            return MessageBrokerType(raw)
        except ValueError:
            valid = ", ".join(f"'{m.value}'" for m in MessageBrokerType)
            raise ValueError(  # noqa: B904
                f"Unsupported MESSAGE_BROKER type: {raw}. Must be one of {valid}."
            )

    @property
    def redis_streams_retention_mode(self) -> str:
        return os.getenv("REDIS_STREAMS_RETENTION_MODE", "after_ack").strip().lower()

    @property
    def redis_streams_maxlen(self) -> int:
        return int(os.getenv("REDIS_STREAMS_MAXLEN", "500000"))

    @property
    def max_concurrent_parsing(self) -> int:
        """Static legacy fallback, used only when no ``ResourceGovernor`` is
        configured (sizing the pre-governor ``asyncio.Semaphore`` and the
        cluster-wide lease limit in that fallback path — see
        ``consumer_concurrency.parse_ceiling``). Production code should
        prefer ``env_max_concurrent_parsing`` / the governor's resolved
        ceiling. Deliberately reuses that same optional accessor (rather
        than re-reading ``os.getenv`` with a string default) so an operator
        deploying with the var set to empty — the shipped compose/helm
        default as of Phase 6, meaning "derive" — doesn't hit
        ``int("")`` here too.
        """
        return self.env_max_concurrent_parsing or _LEGACY_DEFAULT_MAX_CONCURRENT_PARSING

    @property
    def max_concurrent_indexing(self) -> int:
        """See ``max_concurrent_parsing``. The default was previously ``10``,
        which never matched the compose-shipped ``7`` — aligned to ``7``."""
        return self.env_max_concurrent_indexing or _LEGACY_DEFAULT_MAX_CONCURRENT_INDEXING

    @property
    def env_max_concurrent_parsing(self) -> int | None:
        """Raw ``MAX_CONCURRENT_PARSING`` as set by the operator, or ``None``
        when unset/empty so ``ResourceGovernor`` derives a ceiling from
        cgroup/CPU limits instead of falling back to
        ``max_concurrent_parsing``'s static default. Empty string (not just
        a missing key) must also resolve to "derive": the shipped compose
        files pass ``${MAX_CONCURRENT_PARSING:-}`` so the var is always
        *present* in the container's environment, just blank by default."""
        raw = os.getenv("MAX_CONCURRENT_PARSING")
        return int(raw) if raw else None

    @property
    def env_max_concurrent_indexing(self) -> int | None:
        """Raw ``MAX_CONCURRENT_INDEXING`` as set by the operator, or
        ``None`` when unset/empty — see ``env_max_concurrent_parsing``."""
        raw = os.getenv("MAX_CONCURRENT_INDEXING")
        return int(raw) if raw else None

    @property
    def distributed_concurrency_enabled(self) -> bool:
        return os.getenv("DISTRIBUTED_INDEXING_CONCURRENCY", "true").lower() == "true"

    @property
    def concurrency_key_prefix(self) -> str:
        return os.getenv(
            "INDEXING_CONCURRENCY_KEY_PREFIX",
            "pipeshub:indexing:concurrency",
        )

    @property
    def concurrency_lease_seconds(self) -> float:
        return _env_seconds("INDEXING_CONCURRENCY_LEASE_SECONDS", 120.0)

    @property
    def concurrency_renew_interval_seconds(self) -> float:
        return _env_seconds("INDEXING_CONCURRENCY_RENEW_INTERVAL_SECONDS", 30.0)

    @property
    def concurrency_acquire_poll_seconds(self) -> float:
        return _env_seconds("INDEXING_CONCURRENCY_ACQUIRE_POLL_SECONDS", 0.5)

    @property
    def record_lease_wait_seconds(self) -> float:
        """Bounded wait for the per-record lease before giving up.

        Only work on the same record competes for this lease (a duplicate
        delivery, a pipeline stage, a retention sweep), and the task already
        holds an outer indexing slot/semaphore while waiting. An unbounded wait
        here convoys the whole pipeline if several events of one record arrive
        together, so a delivery that waits this long is handed back instead.
        """
        return _env_seconds("INDEXING_RECORD_LEASE_WAIT_SECONDS", 10.0)

    @property
    def concurrency_redis_timeout_seconds(self) -> float:
        """Socket timeout for lease/retry Redis commands.

        Two seconds, not five: this has to fire strictly before any caller's
        own deadline, so redis-py raises its own clean timeout instead of
        having the command cancelled underneath it — a cancelled command
        forces the connection closed (redis-py disconnects on ``BaseException``
        while reading a response), and replacing connections at that rate is
        what exhausted Redis's client limit in production.
        """
        return _env_seconds("INDEXING_CONCURRENCY_REDIS_TIMEOUT_SECONDS", 2.0)

    @property
    def concurrency_redis_max_connections(self) -> int:
        """Connection-pool size for the lease/retry clients, per event loop.

        redis-py defaults to effectively unbounded (``2**31``), so every
        connection a cancelled command destroyed was replaced by a new TCP
        connect. A bounded pool turns that into queueing instead.
        """
        return max(1, _env_int("INDEXING_CONCURRENCY_REDIS_MAX_CONNECTIONS", 32))

    @property
    def concurrency_acquire_max_backoff_seconds(self) -> float:
        """Ceiling on the exponential backoff between lease-acquire attempts.

        The wait used to be a flat 0.5s poll with no backoff and no give-up,
        so load on Redis scaled with the size of the queue waiting on it and
        an error storm sustained itself indefinitely.
        """
        return _env_seconds("INDEXING_CONCURRENCY_ACQUIRE_MAX_BACKOFF_SECONDS", 5.0)

    @property
    def split_index_lease_pools(self) -> bool:
        """Whether light records take their own cluster-wide indexing lease.

        Off until no previous-build replica remains: those admit every record
        into the shared ``indexing`` pool at the full budget, so a separate
        ``indexing:light`` pool is additive during a rolling upgrade and the
        fleet can exceed MAX_CONCURRENT_INDEXING by ``index_light``. The
        node-local per-tier gates are unaffected either way — see
        ``consumer_concurrency.index_lease_pool``.
        """
        return os.getenv("INDEXING_SPLIT_LEASE_POOLS", "false").lower() == "true"

    @property
    def concurrency_failure_budget(self) -> int:
        """Consecutive lease-op failures before a capacity pool fails open.

        Capacity leases (indexing/parsing) are a cluster-wide cap layered on
        top of node-local gates, so continuing under the local gate alone is
        a bounded degradation. The per-record lease is mutual exclusion and
        never fails open — see ``LeaseKind``.
        """
        return max(1, _env_int("INDEXING_CONCURRENCY_FAILURE_BUDGET", 5))

    @property
    def shutdown_task_timeout(self) -> float:
        """How long a stopping indexing consumer lets its in-flight records finish before it releases them.

        The drain and the release (``RELEASE_TIMEOUT_S``) must end inside the process monitor's drain wait, so
        every cut-short attempt is finished before Node stops, and that wait plus Node's inside the container's
        stop grace (compose: 20 + 10 s in a 40 s wait, plus Node's 20 s in a 60 s grace). The rest of the teardown
        (the lease renewer's stop, up to 10 s, then the lifespan) can run past the wait: indexing may exit about
        41 s after the stop, and the connector's drain is then cut short, not the attempts. A deployment with a
        longer grace may raise it: the monitor's wait follows it (Helm: 240 s in a 300 s grace).
        """
        return _env_seconds("SHUTDOWN_TASK_TIMEOUT", 20.0)

    @property
    def max_delivery_attempts(self) -> int:
        """Max times a message can be delivered before being dead-lettered (ACK-ed and discarded)."""
        return _env_int("MAX_DELIVERY_ATTEMPTS", 3)

    @property
    def parse_drain_requeue_limit(self) -> int:
        """How many times one record revision may be handed back, without spending an attempt, because the parsing
        service stopped while it parsed the file. Past it the cut counts as any other failed attempt."""
        return max(0, _env_int("PARSE_DRAIN_REQUEUE_LIMIT", 3))

    @property
    def message_batch_size_simple(self) -> int:
        """Batch size for simple consumers (entity/sync events)."""
        return int(os.getenv("MESSAGE_BATCH_SIZE_SIMPLE", "10"))

    @property
    def message_batch_size_indexing(self) -> int:
        """Batch size for indexing consumers (record events).

        Reading one message per loop iteration adds a full consumer-loop
        round-trip of latency between every task spawn — with high
        MAX_CONCURRENT_* ceilings this becomes the throughput ceiling itself
        even though ``pending_task_ceiling`` (consumer_concurrency.py)
        already caps how many tasks can be in flight, so a bigger batch
        here cannot cause overcommit — it only lets the consumer fill that
        same ceiling faster.
        """
        return int(os.getenv("MESSAGE_BATCH_SIZE_INDEXING", "10"))

    @property
    def record_title_batch_size(self) -> int:
        """Record names written per entity-index write by the title consumer."""
        size = _env_int("RECORD_TITLE_BATCH_SIZE", 100)
        return size if size >= 1 else 100

    @property
    def record_title_flush_seconds(self) -> float:
        """How long a partial batch of record names waits for more before it is written."""
        seconds = _env_seconds("RECORD_TITLE_FLUSH_SECONDS", 2.0)
        return seconds if seconds >= 0.1 else 2.0

    @property
    def message_timeout_ms(self) -> int:
        """Block timeout for reading messages (milliseconds)."""
        return int(os.getenv("MESSAGE_TIMEOUT_MS", "2000"))

    @property
    def record_processing_timeout(self) -> float:
        """Max seconds a single record is allowed to process before being timed out."""
        return _env_seconds("RECORD_PROCESSING_TIMEOUT", 1800.0)

    @property
    def pdf_record_processing_timeout(self) -> float:
        """Budget for PDF records. Docling parses them a page batch at a time,
        so a 200+ page filing under load outlasts the general budget and, with
        no checkpoint, re-parses from page 1 on every retry."""
        return _env_seconds("PDF_RECORD_PROCESSING_TIMEOUT", 5400.0)

    def record_processing_timeout_for(self, extension: object, mime_type: object) -> float:
        """The processing budget for a record with this extension/mimeType."""
        ext = str(extension or "").lower().lstrip(".")
        mime = str(mime_type or "").lower()
        if ext == "pdf" or mime == "application/pdf":
            return self.pdf_record_processing_timeout
        return self.record_processing_timeout

    @property
    def embed_stall_floor_seconds(self) -> float:
        """The least time without a finished embedding batch before a record counts as stalled.
        Sized above the slowest batch measured on a contended four-core host (about 120 s)."""
        return _env_seconds("EMBED_STALL_FLOOR_SECONDS", 360.0)

    @property
    def embed_stall_ceiling_seconds(self) -> float:
        """The most the stall timer is ever stretched to, however slow the recent batches were."""
        return max(self.embed_stall_floor_seconds, _env_seconds("EMBED_STALL_CEILING_SECONDS", 1200.0))

    @property
    def embed_record_ceiling_seconds(self) -> float:
        """Embedding time one chain of attempts may spend before a cut is counted again (6 h)."""
        return _env_seconds("EMBED_RECORD_CEILING_SECONDS", 21600.0)

    @property
    def embed_cut_requeue_delay_seconds(self) -> float:
        """How long the broker holds a record whose attempt was cut after making progress."""
        return _env_seconds("EMBED_CUT_REQUEUE_DELAY_SECONDS", 5.0)

    @property
    def max_record_processing_timeout(self) -> float:
        return max(self.record_processing_timeout, self.pdf_record_processing_timeout)

    @property
    def max_pending_indexing_tasks(self) -> int:
        """Static legacy fallback — prefer
        ``consumer_concurrency.pending_task_ceiling(host)``, which derives
        this from the governor's *resolved* ceilings (this node's actual
        cgroup/CPU limits) and only falls back to this property when no
        governor is configured. Reads ``os.getenv`` directly rather than via
        its string-default form so an empty (not just missing)
        ``MAX_PENDING_INDEXING_TASKS`` — the shipped compose/helm default as
        of Phase 6 — also falls through to the derived expression instead of
        raising on ``int("")``."""
        raw = os.getenv("MAX_PENDING_INDEXING_TASKS")
        if raw:
            return int(raw)
        return max(self.max_concurrent_parsing, self.max_concurrent_indexing) * 4

    @property
    def stale_recovery_interval_seconds(self) -> float:
        return float(os.getenv("STALE_INDEXING_RECOVERY_INTERVAL_SECONDS", "60"))

    @property
    def stale_recovery_startup_grace_seconds(self) -> float:
        default = self.shutdown_task_timeout + 90
        return float(
            os.getenv(
                "STALE_INDEXING_RECOVERY_STARTUP_GRACE_SECONDS",
                str(default),
            )
        )

    @property
    def parse_admission_wait_seconds(self) -> float:
        """How long a record may queue for a parse slot before it is handed
        back to the broker. The processing budget, reused: long enough that a
        queue behind a few Docling conversions drains, and one number fewer to
        tune. ``consumer_concurrency.parse_admission_wait_seconds`` reads it."""
        return self.record_processing_timeout

    @property
    def embedding_gate_wait_cap_seconds(self) -> float:
        """The most a record's budget is paused for queueing at the embedding server's gate."""
        from app.modules.indexing.record_progress import GATE_PAUSE_LIMIT_SECONDS

        return GATE_PAUSE_LIMIT_SECONDS

    @property
    def stale_recovery_after_seconds(self) -> float:
        # Sized to the longest a record can legitimately sit IN_PROGRESS, so
        # the age-based cutoff cannot republish one that is still working.
        # That is not just the budget: `processingStartedAt` is stamped when
        # the consumer picks the message up, while `parse_admission_wait`
        # *pauses* the budget for the queue ahead of it, so a record that
        # waited for a slot and then used its whole budget is older than the
        # budget by the length of that wait. With leases this cutoff is unused
        # (`is_stale` applies one lease interval, backed by ownership); without
        # them it is the only guard, so it has to cover the worst case. A record
        # queues for a parse slot twice (download, then parse), and its batches
        # may pause the budget again at the embedding gate.
        default = (
            self.max_record_processing_timeout
            + 2 * self.parse_admission_wait_seconds
            + self.embedding_gate_wait_cap_seconds
            + self.concurrency_lease_seconds
        )
        return float(os.getenv("STALE_INDEXING_RECOVERY_AFTER_SECONDS", str(default)))

    @property
    def stale_recovery_page_size(self) -> int:
        return int(os.getenv("STALE_INDEXING_RECOVERY_PAGE_SIZE", "100"))

    @property
    def stranded_record_republish_after_seconds(self) -> float:
        """The youngest a waiting record can be before the stranded sweep looks at it.

        Zero disables the sweep. Guards the gap no other recovery path covers:
        a record on a live connector whose event was lost or never published is
        invisible to the stale scan (which only looks at IN_PROGRESS) and to the
        inactive-connector sweep.

        This is a minimum age, not a promise to re-send at that age, so it does
        not need to be sized to the backlog: a record older than this is still
        left alone while the broker shows older work waiting on its lane, and
        each re-send doubles the wait before the next (see
        ``indexing_main._republish_stranded_records``).
        """
        return _env_seconds("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", 3600.0)

    @property
    def stranded_record_pending_max_age_seconds(self) -> float:
        """How long ago a pending (delivered, not acknowledged) event may have been
        published and still hold back the stranded-record sweep on its lane.

        Pending entries of a consumer that stopped are discounted anyway; this caps
        the rest, so one entry nothing finishes cannot hold a lane's waiting records
        for ever. Zero removes the cap.
        """
        return _env_seconds("STRANDED_RECORD_PENDING_MAX_AGE_SECONDS", 24 * 3600.0)

    @property
    def revision_retention_grace_seconds(self) -> float:
        """How old an artifact-set revision or a revision's stage states must be before the
        retention sweep may remove them, once nothing points at or is on that revision.

        Covers a revision being written or flipped to while the sweep reads, and a
        record moving back to earlier content. Zero turns the sweep off (see
        ``app/modules/artifacts/retention.py``).
        """
        return _env_seconds("REVISION_RETENTION_GRACE_SECONDS", 24 * 3600.0)

    @property
    def revision_retention_tick_budget_seconds(self) -> float:
        """Wall-clock time one recovery pass may spend retiring revisions.

        The pass runs inline in the recovery loop (60 s interval), so slow storage
        must not hold up stale-record recovery behind it; the walk resumes where
        the budget stopped it. 0 or less is unbounded.
        """
        return _env_seconds("REVISION_RETENTION_TICK_BUDGET_SECONDS", 20.0)

    @property
    def record_deferral_fields_write(self) -> bool:
        """Whether a record handed back for a model provider's rate limit is given ``deferredUntilMs`` and ``rateLimitedSinceMs``.

        On by default. A process on an older record schema re-applies it at start and refuses a write of a field it does not
        know, so a rolling upgrade or a rollback past this release sets it to false. With it off a rate-limited record is not
        handed back (it is retried and failed on its delivery attempts), and a provider refusal is bounded by the delivery
        backstop only.
        """
        return os.getenv("RECORD_DEFERRAL_FIELDS_WRITE", "true").strip().lower() in {"1", "true", "yes", "on"}

    @property
    def rate_limit_max_wait_seconds(self) -> float:
        """How long a record may be rate-limited by a model provider, counted in wall time from its first hand-back.

        Each hand-back (a call past its sleep allowance, a Retry-After the gateway did not wait out) is uncounted: no delivery
        attempt, no broker redelivery budget. What bounds them is the time since the first one (``rateLimitedSinceMs``, set
        once): past this the record fails with a reason saying so. Not set or not positive: six hours. Needs
        ``RECORD_DEFERRAL_FIELDS_WRITE``.
        """
        value = _env_seconds("RATE_LIMIT_MAX_WAIT_S", 6 * 3600.0)
        return value if value > 0 else 6 * 3600.0

    @property
    def rate_limit_defer_max_seconds(self) -> float:
        """How long a record may wait in total on its source's rate limit.

        A content fetch the source answers with 429 and a Retry-After is put
        back in line until then, and the stranded sweep re-sends it (see
        ``app/modules/indexing/rate_limit_deferral.py``). Counted from the first
        such wait; a limit that would carry the record past this ends it FAILED
        instead, unless the connector's other records were indexed meanwhile,
        which means the record is only waiting its turn and its count starts
        again. Zero turns deferral off, as does a disabled stranded sweep,
        which is what re-sends the record.
        """
        return _env_seconds("INDEXING_RATE_LIMIT_MAX_DEFER_SECONDS", 24 * 3600.0)

    @property
    def vector_membership_backfill_interval_seconds(self) -> float:
        return float(os.getenv("VECTOR_MEMBERSHIP_BACKFILL_INTERVAL_SECONDS", "30"))

    @property
    def vector_membership_backfill_startup_grace_seconds(self) -> float:
        return float(os.getenv("VECTOR_MEMBERSHIP_BACKFILL_STARTUP_GRACE_SECONDS", "30"))

    @property
    def vector_membership_backfill_page_size(self) -> int:
        return int(os.getenv("VECTOR_MEMBERSHIP_BACKFILL_PAGE_SIZE", "50"))

    @property
    def vector_membership_backfill_vrid_pause_ms(self) -> int:
        return int(os.getenv("VECTOR_MEMBERSHIP_BACKFILL_VRID_PAUSE_MS", "20"))

    @property
    def redis_max_deliveries(self) -> int:
        """How many times a message may be handed back without an attempt
        (``RequeueWithoutAttempt``), and stale recovery may hand a record back.

        Distinct from ``max_delivery_attempts``, which counts *processing
        failures*. Without a retry tracker it is also the Redis dead-letter
        backstop on ``times_delivered`` (#2992). With one, a record that kills
        the process is bounded by its unfinished attempts instead
        (``consumer_concurrency.MAX_UNFINISHED_ATTEMPTS``): ``times_delivered``
        also counts every claim after a restart, of entries that never ran.
        """
        return max(
            self.max_delivery_attempts + 1,
            _env_int("REDIS_MAX_DELIVERIES", 10),
        )

    @property
    def fair_scheduling_enabled(self) -> bool:
        """Master switch for consumer-side fair scheduling.

        Enabling it buffers messages in-process and dispatches them out of
        broker order, which switches the Kafka consumer from "commit
        offset+1 per message" to a contiguous commit watermark. Setting this
        to ``false`` restores the exact pre-existing FIFO behavior with zero
        buffering overhead.

        Ships **on**: without it a single connector's backlog takes the whole
        pipeline until it drains, which is the behaviour this exists to fix.
        Note that it is a change in commit protocol, not just a tuning knob,
        so it is worth being deliberate about on an upgrade rather than
        discovering it.
        """
        return os.getenv("FAIR_SCHEDULING_ENABLED", "true").lower() == "true"

    @property
    def fair_scheduling_key_fields(self) -> tuple[str, ...]:
        """Payload fields forming the hierarchical fairness key, outermost
        first, comma-separated.

        The default ``orgId,connectorId`` is deliberate: ``orgId`` separates
        customers but *not* users within one customer -- every user in an org
        shares its ``orgId``, so keying on it alone gives a single-org
        install one queue and no fairness. ``connectorId`` (the connector
        instance id, and the knowledge-base id for uploads) is what separates
        one user's sync from another's. Fairness runs across orgs first, then
        across connectors inside each org.
        """
        raw = os.getenv("FAIR_SCHEDULING_KEY_FIELDS", "orgId,connectorId")
        fields = tuple(part.strip() for part in raw.split(",") if part.strip())
        return fields or ("orgId", "connectorId")

    @property
    def fair_scheduling_quantum(self) -> int:
        """Default DRR quantum: messages per key per round when no
        ``WeightProvider`` is injected."""
        return max(1, _env_int("FAIR_SCHEDULING_QUANTUM", 1))

    @property
    def fair_scheduling_max_buffer(self) -> int:
        """Total buffered messages across every key. Bounds memory, not
        throughput — a full buffer pauses reads, it never drops messages."""
        return max(1, _env_int("FAIR_SCHEDULING_MAX_BUFFER", 2000))

    @property
    def fair_scheduling_max_per_entity(self) -> int:
        """Per-key buffer cap. Exceeding it triggers overflow re-publish
        (the excess message goes to the tail of the topic/stream) rather
        than blocking other keys behind a single noisy one."""
        return max(1, _env_int("FAIR_SCHEDULING_MAX_PER_ENTITY", 500))

    @property
    def fair_scheduling_parallel_partitions(self) -> bool:
        """Let one Kafka partition have several records in flight at once.

        On by default when the per-record lease (``DISTRIBUTED_INDEXING_CONCURRENCY``) and fair scheduling
        are on; an explicit ``FAIR_SCHEDULING_PARALLEL_PARTITIONS`` of either value always wins. Ordering within
        a partition is not needed for correctness: the record lease and the replay guards order the work of one
        record, as they do on Redis Streams and the Postgres broker. Off, a partition runs one record at a time,
        so a small org's events whose connector shares a partition with a bulk sync wait behind all of it
        whatever the fair scheduler decides.

        The consumer holds a partition for a record's whole
        lifetime today, so with a single-partition ``record-events`` it
        indexes exactly one record at a time no matter how high
        ``MAX_CONCURRENT_INDEXING`` is set. Turning this on moves the
        serialisation boundary from the partition to the individual record,
        so concurrency comes from the pipeline gates instead of the topic's
        partition count.

        Requires fair scheduling (the commit watermark): without it,
        completing offsets out of order within a partition would commit past
        work that has not finished.
        """
        explicit = os.getenv("FAIR_SCHEDULING_PARALLEL_PARTITIONS")
        if explicit is not None and explicit.strip():
            return explicit.strip().lower() == "true"
        return self.distributed_concurrency_enabled and self.fair_scheduling_enabled

    @property
    def fair_scheduling_lane_count(self) -> int:
        """Number of broker lanes for the indexing topic.

        ``1`` means no laning: the producer is left unwrapped and the publish
        path is byte-for-byte what it was before lanes existed. Above 1 --
        which is the default -- records are placed by fairness key so one
        key's backlog never sits in front of another's, which is what lets a
        full buffer pause a single lane instead of stalling every key behind
        it.

        On Kafka a lane *is* a partition, so this only switches key-based
        routing on; the real lane count is the topic's partition count
        (``KAFKA_TOPIC_PARTITIONS``, applied by the Node admin service: 32
        for a topic it creates, and an existing topic grown only when that is
        set explicitly). On
        Redis Streams this is the actual number of ``record-events.N``
        streams and must match on producers and consumers.
        """
        if os.getenv("MESSAGE_BROKER", "").strip().lower() == MessageBrokerType.POSTGRES.value:
            # The PostgreSQL queue orders deliveries of one message key. A lane key (the connector) as that key made every record of a
            # connector wait for the one before it; with no lanes the key is the record, and records index side by side.
            return 1
        return max(1, _env_int("FAIR_SCHEDULING_LANE_COUNT", 8))

    @property
    def indexing_consume_lanes(self) -> frozenset[int] | None:
        """The ``record-events`` lanes this indexing replica reads, from
        ``INDEXING_CONSUME_LANES`` (e.g. ``0-5`` or ``6,7``); None, the
        default, means every lane.

        Redis Streams only. Run replicas with disjoint sets to give the
        connectors placed on some lanes indexing capacity of their own; every
        lane must be read by some replica. A malformed value stops startup
        rather than quietly reading every lane.
        """
        raw = os.getenv("INDEXING_CONSUME_LANES", "").strip()
        return parse_lane_set(raw) if raw else None

    @property
    def fair_scheduling_lane_assignment(self) -> str:
        """How a Redis Streams producer picks a connector's lane.

        ``assigned`` (the default): each connector is given the least-loaded
        lane once and the choice is recorded in Redis
        (``lanes/assignment.py``), so connectors stop sharing a lane by
        chance. ``hash``: the lane is a hash of the connector id, as before
        the lane map; set it on every service to switch the feature off.
        Kafka always places by key. Anything else is treated as ``assigned``,
        with a warning, so a mistyped rollback does not pass silently.
        """
        return _env_choice("FAIR_SCHEDULING_LANE_ASSIGNMENT", "assigned", ("assigned", "hash"))

    @property
    def fair_scheduling_lane_cache_seconds(self) -> float:
        """How long a producer trusts a connector's looked-up lane before
        reading it from Redis again. A lane only changes when a connector is
        moved, and a move waits out this long before it is fenced."""
        return _env_seconds("FAIR_SCHEDULING_LANE_CACHE_SECONDS", 60.0)

    @property
    def kafka_topic_partitions(self) -> int:
        """Partitions for topics the Python services create on Kafka (pipeline stage
        topics): the same ``KAFKA_TOPIC_PARTITIONS`` and default (32) the Node admin
        applies to a ``record-events`` it creates, so both sides lane the same way."""
        return max(1, _env_int("KAFKA_TOPIC_PARTITIONS", 32))

    @property
    def fair_scheduling_lane_key_field(self) -> str:
        """Payload field a lane is chosen from.

        Defaults to the *innermost* fairness level, ``connectorId``: lanes
        have to separate what the scheduler separates, and ``orgId`` alone
        cannot separate two users of the same org.
        """
        return os.getenv("FAIR_SCHEDULING_LANE_KEY_FIELD", "connectorId")

    @property
    def fair_scheduling_laned_topics(self) -> tuple[str, ...]:
        """Topics subject to lane routing. Only the indexing topic by
        default -- entity and sync events are low volume with no fairness
        problem to solve."""
        raw = os.getenv("FAIR_SCHEDULING_LANED_TOPICS", Topic.RECORD_EVENTS.value)
        topics = tuple(part.strip() for part in raw.split(",") if part.strip())
        return topics or (Topic.RECORD_EVENTS.value,)

    @property
    def fair_scheduling_metrics_per_connector(self) -> bool:
        """Label the dispatch counter by connector as well as org.

        Off by default because it multiplies that metric's series count by
        the number of connector instances, which is unbounded. Worth turning
        on for a single-org install, where labelling by org alone collapses
        every connector into one series and the per-connector share -- the
        thing fair scheduling exists to produce -- becomes invisible.
        """
        return (
            os.getenv("FAIR_SCHEDULING_METRICS_PER_CONNECTOR", "false").lower()
            == "true"
        )

    @property
    def fair_scheduling_max_remembered_positions(self) -> int:
        """Kafka: how many messages the consumer may read past connectors at
        their cap, remembering only each one's partition and offset (about
        200 bytes apiece with its commit-watermark entry, so ~40 MB at the
        default). Past it, a lane whose next message belongs to such a
        connector stops until it drains. ``0`` turns reading past off.
        Redis Streams ignores it."""
        return max(0, _env_int("FAIR_SCHEDULING_MAX_REMEMBERED_POSITIONS", 200_000))

    @property
    def fair_scheduling_org_share_floor(self) -> int:
        """The fewest buffer places an org is held to while other orgs have work: each org's share is the buffer
        divided by the orgs with work, never less than this, and an org alone keeps this many places free for the
        next. ``0`` turns the per-org share off."""
        return max(0, _env_int("FAIR_SCHEDULING_ORG_SHARE_FLOOR", 100))

    @property
    def fair_scheduling_max_dwell_seconds(self) -> float:
        """How long a buffered offset may go unresolved before the consumer
        force-commits past it. Bounds the damage from a dispatch path that
        fails to settle its watermark claim: without it, one such offset
        stalls every later commit on its partition until a restart. Kafka
        only: Redis Streams ignores it and keeps a held entry for as long as
        its ownership refresh works."""
        return _env_seconds("FAIR_SCHEDULING_MAX_DWELL_SECONDS", 900.0)

    @property
    def connector_state_refresh_seconds(self) -> float:
        """How long the indexing consumer trusts that a connector is on before
        reading it again, when it settles the queued events of turned-off and
        removed connectors as they are read. Only "on" is remembered: "off" or
        "removed" is read afresh for every batch before anything is settled,
        so turning a connector back on takes effect at once. A connector
        turned off less than this long ago has its events skipped by the
        handler one by one, as before. ``0`` turns read-time settling off."""
        return _env_seconds("INDEXING_CONNECTOR_STATE_REFRESH_SECONDS", 15.0)

    @property
    def priority_lane_heavy_limit(self) -> int:
        """Heavy-tier records the priority consumer (``record-events-priority``) runs at once,
        per worker process. Small next to the normal pools: the lane exists to read a record
        now, not to index faster. It also bounds the lane's heavy parses."""
        return max(1, _env_int("PRIORITY_LANE_HEAVY_LIMIT", 1))

    @property
    def priority_lane_light_limit(self) -> int:
        """Light-tier records the priority consumer runs at once, per worker process."""
        return max(1, _env_int("PRIORITY_LANE_LIGHT_LIMIT", 3))


messaging_env = MessagingEnvConfig()


# Far above any lane count in use; it only stops a typo such as "0-1000000000"
# from expanding into a set that exhausts memory before the range check.
MAX_LANE = 4095


def parse_lane_set(raw: str) -> frozenset[int]:
    """``"0-5,7"`` -> {0, 1, 2, 3, 4, 5, 7}. Raises ValueError on anything else."""
    lanes: set[int] = set()
    for part in raw.split(","):
        first, sep, last = part.strip().partition("-")
        try:
            low = int(first)
            high = int(last) if sep else low
        except ValueError:
            raise ValueError(f"Not a lane or lane range: {part.strip()!r} in {raw!r}") from None
        if low < 0 or high < low:
            raise ValueError(f"Not a lane or lane range: {part.strip()!r} in {raw!r}")
        if high > MAX_LANE:
            raise ValueError(f"Lane {high} in {raw!r} is outside 0..{MAX_LANE}")
        lanes.update(range(low, high + 1))
    return frozenset(lanes)


def get_message_broker_type() -> MessageBrokerType:
    """Convenience wrapper around ``messaging_env.message_broker_type``."""
    return messaging_env.message_broker_type


# ---------------------------------------------------------------------------
# Retry backoff (shared by the Kafka and Redis Streams indexing consumers)
# ---------------------------------------------------------------------------

# Backoff applied to a re-queued (retried) message, stamped as an absolute
# "not before" timestamp so the delay can be honored on the consume side
# (before any semaphore is acquired) instead of held during re-queue.
RETRY_BACKOFF_BASE_SECONDS = 15.0
RETRY_BACKOFF_FACTOR = 4.0
RETRY_BACKOFF_MAX_SECONDS = 300.0


def compute_retry_backoff_seconds(retry_count: int) -> float:
    """Exponential backoff for a re-queued message: ~15s, 60s, 240s (capped at 300s)."""
    delay = RETRY_BACKOFF_BASE_SECONDS * (RETRY_BACKOFF_FACTOR ** max(retry_count - 1, 0))
    return min(delay, RETRY_BACKOFF_MAX_SECONDS)


# ---------------------------------------------------------------------------
# Connection models
# ---------------------------------------------------------------------------


class RedisConfig(BaseModel):
    """Base Redis connection configuration."""

    host: str = "localhost"
    port: int = 6379
    password: str | None = None
    db: int = 0
    # Set through the admin UI and stored in the encrypted KV config. Kept on
    # the model so it reaches `RedisConnectionConfig.from_host_port(tls=...)`:
    # an install that enabled TLS there has no `REDIS_TLS_ENABLED` env var,
    # and dropping the flag connects it in plaintext.
    tls: bool = False


class RedisStreamsConfig(RedisConfig):
    """Redis Streams configuration (extends RedisConfig)."""

    retention_mode: Literal["after_ack", "maxlen"] = Field(
        default="after_ack",
        description=(
            "after_ack: streams are only trimmed below what every consumer group has "
            "finished with (see redis_streams/retention.py). maxlen: legacy producer-side "
            "XADD MAXLEN, which drops unconsumed events once a stream exceeds max_len."
        ),
    )
    max_len: int = Field(default=500000, description="Max stream length: caps streams with no consumer group; with retention_mode maxlen it caps every stream via XADD and drops unconsumed events")
    topic_max_len: dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Per-topic cap applied by every XADD to that topic (approximate MAXLEN), whatever retention_mode: a topic "
            "listed here keeps about that many entries and drops older ones, consumed or not. Topics not listed are unchanged."
        ),
    )
    block_ms: int = Field(default=2000, description="XREADGROUP block timeout in ms")
    batch_size: int = Field(
        default=1,
        description="Messages per XREADGROUP call (default 1 for indexing; overridden to 10 for simple consumers)"
    )
    claim_min_idle_ms: int = Field(
        default=30000,
        description="Min idle time in ms before XAUTOCLAIM can steal a pending message",
    )
    stopped_consumer_after_ms: int | None = Field(
        default=None,
        description=(
            "How long a consumer and its pending entries may go untouched before it counts as "
            "stopped (its entries are reclaimed and no longer hold back the stranded-record "
            "sweep). Default: 10 x claim_min_idle_ms, at least 60s"
        ),
    )
    client_id: str = "pipeshub"
    group_id: str = "default_group"
    topics: list[str] = Field(default_factory=list)
    broadcast: bool = Field(
        default=False,
        description=(
            "Every process that subscribes sees every message (a consumer group would "
            "hand each message to one member). The subscriber reads from the stream's "
            "tail with a position of its own and joins no group, so a process that dies "
            "leaves nothing on the server: Redis never expires a group."
        ),
    )
