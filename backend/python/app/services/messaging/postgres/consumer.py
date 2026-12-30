"""Consumer for ``MESSAGE_BROKER=postgres``: simple (entity, sync, config events) and indexing (record events) in one class.

A claim counts a delivery attempt and hides the row for ``claim_min_idle_ms``; a heartbeat keeps the rows this consumer is still working
on hidden, so a long record is not handed to a second consumer, while a crashed consumer's rows reappear after the idle time with the
attempt counted. A planned stop gives back the attempts of the claims it cut, so restarts do not use up a message's attempts. A
transient failure makes the row visible again after a backoff; a delivery that reaches ``MAX_DELIVERY_ATTEMPTS`` (or fails
terminally) is marked dead, after telling the disposition sink so the record it names is left in a terminal status.

Left out on purpose, because they exist for a fleet on a shared broker: lanes, the fair (DRR) scheduler, the resource governor's
parse gates and the capacity leases. The indexing variant runs up to ``MAX_CONCURRENT_INDEXING`` handlers at once; the consumer of
the priority topic runs up to its lane's cap, with no per-org share and no backpressure pause (neither exists for this broker).
"""

import asyncio
import contextlib
import json
import logging
import math
import os
import socket
import threading
import time
import uuid
from collections import Counter
from contextvars import ContextVar
from logging import Logger
from typing import TYPE_CHECKING, Any, override

from app import platform_events
from app.core.db.errors import CommitOutcomeUnknown, ConnectionLost, PoolTimeout
from app.core.envelope import (
    DuplicateEnvelope,
    EnvelopeRejected,
    Inbox,
    configured_admission_valid,
    ctx_of,
    decode_message,
    late_fields,
    max_age_seconds,
    new_admission,
    open_configured,
    open_stream_message,
    record_processed,
    refresh_envelope,
    within_lifetime,
)
from app.core.org_context import bind_optional, spawn_detached, spawn_in_request
from app.core.org_context import pop as pop_org
from app.core.org_context import push as push_org
from app.modules.indexing.embed_resume import stamp_delivery_id
from app.modules.indexing.record_progress import (
    RecordProgress,
    begin_progress,
    end_progress,
    new_progress,
)
from app.modules.pipeline.leases import holding_record_lease
from app.services.messaging import broker_events, message_log, record_budget
from app.services.messaging.config import (
    IndexingEvent,
    MessageHandler,
    RedisStreamsConfig,
    StreamMessage,
    compute_retry_backoff_seconds,
    messaging_env,
)
from app.services.messaging.consumer_concurrency import (
    RELEASE_TIMEOUT_S,
    ParseAdmissionTimeout,
    ProgressRequeue,
    RequeueWithoutAttempt,
    backstop_give_up_reason,
    requeue_after_productive_cut,
    work_key,
)
from app.services.messaging.disposition import (
    describe_message,
    keep_stale_delete,
    notify_abandoned,
)
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
    is_expected_outcome,
)
from app.services.messaging.inbox import PgInbox
from app.services.messaging.interface.consumer import IMessagingConsumer
from app.services.messaging.membership import register_group
from app.services.messaging.message_log import bound_message
from app.services.messaging.postgres.queue import Delivery, PgQueue
from app.services.messaging.storage_protocol import tagged
from app.services.pg_runtime import QUEUE_CHANNEL, PgListener, listen_dsn
from app.services.resource_governor.signals import LeaseWaitMeter
from app.utils import error_class
from app.utils import indexing_timing as timing
from app.utils.error_class import error_text
from app.utils.logging_fields import log_fields, log_once
from app.utils.request_context import bind_context, context_from_envelope, reset_context

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterator

    from app.core.org_context import OrgContext
    from app.services.distributed.interface import IDistributedLeaseManager
    from app.services.messaging.consumer_concurrency import PriorityLane, StageAdmission
    from app.services.messaging.disposition import AbandonedMessageSink
    from app.services.messaging.precision_check import PrecisionHandBack
    from app.services.messaging.scheduling.interface import IndexingFairness
    from app.services.messaging.worker_loop import WorkerLoop

_SWEEP_EVERY_S = 60.0
_INDEX_POOL = "pg-queue-indexing"
_SAFETY_NET_S = 300.0  # longest an idle consumer with a LISTEN connection sleeps
_HANDBACK_CAP_S = 60.0   # longest the per-message back-off of hand-backs grows to
_NACK_RETRY_S = (1.0, 10.0)   # first and longest wait between tries of an outage hand-back's nack while the database is still away
_HANDBACK_TABLE_MAX = 10_000   # hand-back counts kept in memory


class ClaimLost(Exception):
    """This consumer no longer holds the delivery (another claimed it, or its claim lapsed): nothing is run, acknowledged, retried or reported for it."""


class AdmissionWriteError(Exception):
    """The record that a delivery's message was opened could not be written; the delivery fails transiently and is retried."""


def _within_lifetime(delay: float) -> float:
    """A refunded wait, capped at two thirds of the envelope lifetime.

    The message is signed again at the nack, so the wait is its age when it is next claimed; the last third of the
    lifetime is the margin for clock skew. The default lifetime (900 s) leaves the 600 s precision wait as it is.
    """
    return min(delay, max_age_seconds() * 2 / 3)


def _handback_base_s() -> float:
    return float(os.getenv("PG_QUEUE_HANDBACK_BASE_S", "1"))


def _handback_limit() -> int:
    """Hand-backs of one message (in this process) after which one that counts toward the backstop is charged as a failed attempt."""
    return int(os.getenv("PG_QUEUE_HANDBACK_LIMIT", "200"))


#: Seconds a delivery that ended early (budget, cancel) waits for its handler, on the worker loop, to finish its cleanup, which still
#: writes the record. The record lease stays held and renewed meanwhile; past it the lease is released, so a stuck cleanup cannot
#: hold the record for ever.
_UNWIND_WAIT_S = 300.0


class _LeaseState:
    """What ``requeue_after_productive_cut`` asks of a lease handle: whether the record lease was lost."""

    def __init__(self, *, lost: bool) -> None:
        self.lost = asyncio.Event()
        if lost:
            self.lost.set()


class RecordHeld(RequeueWithoutAttempt):
    """The record's lease is held by another delivery (a stage rewriting the record, a duplicate): not a reason to pause a consumer."""

    pauses_consumer = False


class NotDueYet(RequeueWithoutAttempt):
    """The message carries a ``_retry_not_before`` that has not come: it waits in the queue, not as a failure and holding no slot."""

    counts_toward_backstop = False
    pauses_consumer = False


def _seconds_until_due(payload: dict[str, Any]) -> float:
    """Seconds until the payload's ``_retry_not_before``; 0 when it has passed, is missing or is malformed (NaN and inf included), as
    on the Kafka consumer."""
    try:
        not_before = float(payload.get("_retry_not_before") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return max(0.0, not_before - time.time()) if math.isfinite(not_before) else 0.0


def _retry_base_s() -> float:
    return float(os.getenv("PG_QUEUE_RETRY_BASE_S", "5"))


class DatabaseUnavailable(RequeueWithoutAttempt):
    """The handler failed only because the database could not be reached: handed back without an attempt, so a failover or a run of
    dropped connections cannot dead-letter good work. Its hand-backs count toward the backstop, which ends a handler that never recovers."""

    pauses_consumer = False


class StaleDeleteNotSaved(DatabaseUnavailable):
    """A ``deleteRecord`` refused for its age whose entry for the janitor could not be stored: handed back until it can, without a
    limit, since dead-lettering it would leave what the record left in storage for good."""

    counts_toward_backstop = False


def _database_unavailable(e: BaseException) -> bool:
    """Whether ``e`` is a lost connection or a pool wait, itself or through explicit ``raise ... from`` wrappers that say nothing else.

    A commit whose outcome is unknown may have applied, so a rerun can repeat its effect: it keeps counting attempts, as a statement
    timeout does. A wrapper that is a bug type or is stamped with another class decides the failure itself. A misconfigured address is
    no outage and keeps counting: a wrong password or database name never becomes a ConnectionLost (the kernel re-raises those), and a
    host name that does not resolve is excluded here.
    """
    seen: set[int] = set()
    link: BaseException | None = e
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        if isinstance(link, CommitOutcomeUnknown):
            return False
        if isinstance(link, (ConnectionLost, PoolTimeout)):
            # a host name that does not resolve is a wrong address, not an outage: waiting cannot fix it (EAI_AGAIN is the resolver's own outage)
            cause = link.__cause__
            return not (isinstance(cause, socket.gaierror) and cause.errno != socket.EAI_AGAIN)
        # a query log stamps a wrapper with the class of its chain, so a pool wait's wrapper can read "timeout"
        if isinstance(link, (ValueError, *error_class.OUR_BUGS)):
            return False
        if getattr(link, "log_error_class", None) not in (None, "unavailable", "timeout"):
            return False
        link = link.__cause__
    return False


@contextlib.contextmanager
def _queue_write(reason: str) -> "Iterator[None]":
    """A nack or dead update that raised settled nothing: index.end says so, and the error propagates (the claim expires and
    the row is handed out again)."""
    try:
        yield
    except Exception as e:
        _note_end(disposition="retry", reason=reason, settle_error=e)
        raise


# How the delivery being settled in this task ended, for its ``message.consumed`` event. Set where the queue write is asked for;
# ``requeued`` (handed back to wait, no attempt used) only once the write was made.
_settled: ContextVar["list[str] | None"] = ContextVar("pg_delivery_settled", default=None)


def _note_settled(how: str) -> None:
    box = _settled.get()
    if box is not None:
        box[0] = how


# Why it ended so, for the same event: ``reason`` and ``error_class``. A record's delivery takes both from its index.end.
_why: ContextVar["dict[str, Any] | None"] = ContextVar("pg_delivery_why", default=None)


def _note_end(*, settle_error: BaseException | None = None, **facts: object) -> bool:
    """``timing.note`` for a fact about how the delivery ended, kept for ``message.consumed`` too: a delivery that is not a
    record's (an entity, sync or config event) has no timeline to keep it. Returns what ``timing.note`` does.

    ``settle_error``: the error of the queue write that should have settled the delivery. Only for the event: a record's
    index.end keeps the error of the work itself."""
    why = _why.get()
    if why is not None:
        if facts.get("reason") is not None:
            why["reason"] = facts["reason"]
        exc = settle_error or facts.get("exc")
        if isinstance(exc, BaseException):
            why["error_class"] = error_class.classify_error(exc)
            why.setdefault("reason", "exception")
        if settle_error is not None:
            why["settle_class"] = why["error_class"]
    return timing.note(**facts)


def _default_reason(reason: str) -> None:
    """The reason for ``message.consumed`` when nothing said a more exact one."""
    why = _why.get()
    if why is not None:
        why.setdefault("reason", reason)


def _announce_consumed(d: Delivery, outcome: str, started: float, why: "dict[str, Any]") -> None:
    """One delivery ended. The message type and the lag are read from the body (its ``eventType``, and the ``timestamp`` its
    producer stamped, when it has one) only when somebody listens."""
    if not platform_events.has_listeners("message.consumed"):
        return
    try:
        raw = decode_message(d.value)
    except ValueError:
        raw = None
    body = raw if isinstance(raw, dict) else {}
    payload = body.get("payload")
    broker_events.consumed(
        "postgres",
        d.topic,
        body.get("eventType"),
        outcome=outcome,
        duration_seconds=time.perf_counter() - started,
        lag=broker_events.lag_ms(body.get("timestamp"), payload.get("_retry_not_before") if isinstance(payload, dict) else None),
        reason=why.get("reason"),
        error_class=why.get("error_class"),
    )


class _ExpectedOutcome(str):
    """The error text of an outcome nobody acts on (deleted while indexed, refused by
    the source), so settling it does not log a second, warning-level line."""

class PgMessagingConsumer(IMessagingConsumer):
    def __init__(
        self,
        logger: Logger,
        config: RedisStreamsConfig,
        *,
        indexing: bool = False,
        disposition_sink: "AbandonedMessageSink | None" = None,
        queue: PgQueue | None = None,
        concurrency_manager: "IDistributedLeaseManager | None" = None,
        stage_admission: "StageAdmission | None" = None,
        priority_lane: "PriorityLane | None" = None,
        worker: "WorkerLoop | None" = None,
        precision_filter: "PrecisionHandBack | None" = None,
        fairness: "IndexingFairness | None" = None,
        inbox: Inbox | None = None,
    ) -> None:
        self.inbox = inbox  # simple consumers: skips events this group already finished (see app.services.messaging.inbox)
        self.precision_filter = precision_filter  # hands back events that would write vectors of the wrong precision
        self._fairness = fairness  # claim steps: which topics to claim from, in what order and amounts
        self._worker = worker  # the loop the indexing handler runs on; claims, heartbeats and settling stay on this one
        self.stage_admission = stage_admission  # a pipeline-stage consumer: its own permits and lease pool, no record lease
        self.priority_lane = priority_lane  # the consumer of the priority topic: its own handler cap and lease pool
        self.governor = None  # no resource governor (see the module docstring); consumer_concurrency reads it and falls back to MAX_CONCURRENT_INDEXING
        self.concurrency_manager = concurrency_manager  # cluster-wide cap on records indexing at once, across worker processes
        self._leases: set[tuple[str, str]] = set()
        self.lease_meter = LeaseWaitMeter()  # how long a delivery waits for its cluster slot (this broker has no admission backlog to hold one)
        # A delivery's record lease -> the task driving it, and the record leases the manager reported lost: the driver is cancelled
        # when its lease is not renewed, so a delivery whose lease lapsed stops writing (as on the other indexing consumers).
        self._lease_tasks: dict[tuple[str, str], asyncio.Task] = {}
        self._lost_leases: set[tuple[str, str]] = set()
        self.logger = logger
        self.config = config
        self.indexing = indexing
        # The name its claims are taken under, which the indexing membership check reads (``membership.PgClaimCheck``).
        self.consumer_name = tagged(config.client_id) if indexing else config.client_id
        if indexing:
            register_group(config.group_id, list(config.topics))
        self.disposition_sink = disposition_sink
        self.queue = queue or PgQueue()
        self.running = False
        self.message_handler: MessageHandler | None = None
        self.capacity_gate: "Callable[[], bool] | None" = (
            None  # same hook as the Redis consumers
        )
        self._tasks: set[asyncio.Task] = set()
        self._loop_task: asyncio.Task | None = None
        self._beat_task: asyncio.Task | None = None
        self._held: dict[tuple[str, int], Delivery] = {}
        # Deliveries that sent a refunding nack: from then on their row may be another consumer's claim at the same attempt count,
        # so a stop must not give it back.
        self._refunding: set[tuple[str, int]] = set()
        self._wake: asyncio.Event | None = None
        self._beat_wake = asyncio.Event()
        self._ordered = False
        self._listener: PgListener | None = None
        self._last_sweep = 0.0
        self._paused_until = 0.0         # a stage that asked for hand-backs is not claimed from until then (monotonic seconds)
        self._handbacks: dict[tuple[str, int], int] = {}      # hand-backs per message, for the back-off and the backstop
        self._handback_log: dict[str, int] = {}               # reason -> count since the last summary line
        # Deliveries whose message this process verified, by (topic, message id, attempts): "aged" when the message passed the age
        # check itself, "stored" when it was past the age and a stored admission or its time in the queue let it past; and whether
        # the admission is written (``_open``). Dropped when the delivery settles.
        self._opened: dict[tuple[str, int, int], tuple[str, bool]] = {}

    @property
    def _visibility_s(self) -> float:
        return max(self.config.claim_min_idle_ms / 1000.0, 5.0)

    async def initialize(self) -> None:
        for topic in self.config.topics:
            created = await self.queue.ensure_group(
                topic,
                self.config.group_id,
                from_start=not self.config.broadcast,
                ephemeral=self.config.broadcast,
            )
            if created:
                self.logger.info(
                    "Created consumer group %s for topic %s",
                    self.config.group_id,
                    topic,
                )

    async def cleanup(self) -> None:
        if self._listener is not None:
            await self._listener.stop()
            self._listener = None
        if self.config.broadcast:
            for topic in self.config.topics:
                try:
                    await self.queue.drop_group(topic, self.config.group_id)
                except Exception as e:
                    self.logger.warning(
                        "Could not drop consumer group %s on %s: %s",
                        self.config.group_id,
                        topic,
                        error_text(e),
                    )

    @override
    async def start(self, message_handler: MessageHandler) -> None:
        self.running = True
        self.message_handler = message_handler
        await self.initialize()
        self._wake = asyncio.Event()
        ordered = {
            t.strip()
            for t in os.getenv("PG_QUEUE_ORDERED_TOPICS", "record-events").split(",")
            if t.strip()
        }
        self._ordered = any(
            t in ordered or t.split(".")[0] in ordered for t in self.config.topics
        )
        dsn = listen_dsn()
        if dsn is not None:
            topics = set(self.config.topics)
            self._listener = PgListener(
                dsn,
                QUEUE_CHANNEL,
                lambda t: self._wake.set() if t in topics else None,
                on_reconnect=lambda: self._wake.set(),
                on_lost=lambda: self._wake.set(),  # wake to start polling: a notification can no longer be trusted to arrive
            )
            self._listener.start()
        self._loop_task = spawn_detached(self._consume_loop())
        self._beat_task = spawn_detached(self._heartbeat_loop())
        self.logger.info(
            "Started PostgreSQL queue consumer %s on %s",
            self.config.group_id,
            self.config.topics,
        )

    @override
    async def stop(self, message_handler: MessageHandler | None = None) -> None:
        self.running = False
        deliveries = [t for t in (self._loop_task, *self._tasks) if t is not None]
        for t in deliveries:
            t.cancel()
        # The heartbeat outlives them: a cancelled delivery keeps its lease and claim renewed while its handler cleans up.
        await asyncio.gather(*deliveries, return_exceptions=True)
        await self._give_back(list(self._held.values()))
        self._held.clear()
        if self._beat_task is not None:
            self._beat_task.cancel()
            await asyncio.gather(self._beat_task, return_exceptions=True)
        self._tasks.clear()
        await self.cleanup()

    @override
    def is_running(self) -> bool:
        return self.running

    def _concurrency(self) -> int:
        if self.stage_admission is not None:
            return self.stage_admission.limit
        if self.priority_lane is not None:
            return self.priority_lane.limit
        return max(1, messaging_env.max_concurrent_indexing) if self.indexing else 1

    # -- loops ---------------------------------------------------------------------------------------------------
    async def _consume_loop(self) -> None:
        poll_s = (
            self.config.block_ms / 1000.0
            if self._listener is not None
            else min(self.config.block_ms / 1000.0, 1.0)
        )
        assert self._wake is not None
        failures = message_log.LoopFailures(self.logger)
        while self.running:
            try:
                if self.capacity_gate is not None and not self.capacity_gate():
                    await asyncio.sleep(min(poll_s, 0.5))
                    continue
                paused_for = self._paused_until - time.monotonic()
                if paused_for > 0:
                    # a paused stage claims nothing (no claim and hand-back churn); a NOTIFY or the end of the pause ends the wait
                    self._wake.clear()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self._wake.wait(), timeout=min(paused_for, _SAFETY_NET_S))
                    continue
                free = self._concurrency() - len(
                    self._tasks
                )  # handlers that may start now
                if free <= 0:
                    await asyncio.sleep(0.05)
                    continue
                self._wake.clear()
                batch = await self._claim(
                    self.config.group_id,
                    self.config.topics,
                    self.consumer_name,
                    min(free, max(self.config.batch_size, 1))
                    if self.indexing
                    else max(self.config.batch_size, 1),
                    self._visibility_s,
                    ordered=self._ordered,
                )
                if not batch:
                    await self._idle(poll_s)
                    continue
                for d in batch:
                    self._held[(d.topic, d.message_id)] = d
                self._beat_wake.set()
                if self.indexing:
                    for d in batch:
                        t = spawn_detached(self._run_one(d))
                        self._tasks.add(t)
                        t.add_done_callback(self._tasks.discard)
                else:
                    for d in batch:
                        if not self.running:
                            break
                        await self._run_one(d)
            except asyncio.CancelledError:
                break
            except Exception as e:
                failures.failed(e, retry_in_s=1)
                await asyncio.sleep(1)

    async def _claim(self, group: str, topics: list[str], consumer: str, limit: int, visibility_s: float, *, ordered: bool) -> list[Delivery]:
        """``queue.claim``; with claim steps, one single-topic claim per step, in the order and amounts they give, up to ``limit`` rows."""
        steps = self._fairness.claim_steps if self._fairness else None
        if steps is None:
            return await self.queue.claim(group, topics, consumer, limit, visibility_s, ordered=ordered)
        out: list[Delivery] = []
        for topic, rows in steps(limit, Counter(t for t, _ in self._held)):
            if len(out) >= limit:
                break
            if rows > 0:
                out += await self.queue.claim(group, [topic], consumer, min(rows, limit - len(out)), visibility_s, ordered=ordered)
        return sorted(out, key=lambda d: d.message_id)

    async def _idle(self, poll_s: float) -> None:
        """Wait for a NOTIFY. With a LISTEN connection nothing polls: the only timer is the moment a retry backoff ends or a claim
        expires (neither sends a notification), capped at ``_SAFETY_NET_S``. Without one, or while the connection is down or silent, poll every ``poll_s``."""
        assert self._wake is not None
        wait = poll_s
        if self._listener is not None and self._listener.healthy():
            wait = _SAFETY_NET_S
            try:
                due = await self.queue.next_due(
                    self.config.group_id, self.config.topics
                )
                if due is not None:
                    # On an ordered group a delivery that is already due but was not handed out is waiting behind a live claim of its
                    # key; that ends with an ack, which sends no notification. Poll at the normal rate, not every 0.1 s.
                    floor = poll_s if (due <= 0 and self._ordered) else 0.05
                    wait = min(max(due, floor) + 0.05, _SAFETY_NET_S)
            except Exception as e:
                self.logger.warning("Could not read the next due time: %s", error_text(e))
                wait = poll_s
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._wake.wait(), timeout=wait)

    async def _heartbeat_loop(self) -> None:
        """Keep the claims being worked on hidden, keep an ephemeral group alive, and sweep (whether or not the consumer is idle)."""
        while self.running or self._leases:  # stopping: until the cancelled deliveries have let their leases go
            # an idle consumer with nothing held wakes only for the sweep; claiming something wakes it at once
            busy = bool(self._held) or self.config.broadcast
            self._beat_wake.clear()
            woken = True
            try:
                await asyncio.wait_for(
                    self._beat_wake.wait(),
                    timeout=self._visibility_s / 3 if busy else _SWEEP_EVERY_S,
                )
            except asyncio.TimeoutError:
                woken = False
            if woken and self._held:
                await asyncio.sleep(self._visibility_s / 3)
            held = list(self._held.values())
            try:
                if held:
                    await self.queue.extend(
                        self.config.group_id, held, self._visibility_s
                    )
                await self._renew_leases()
                sweep_due = time.monotonic() - self._last_sweep > _SWEEP_EVERY_S
                # a durable group is refreshed too, less often: the janitor drops one nobody has read for weeks
                if self.config.broadcast or sweep_due:
                    await self.queue.touch(self.config.group_id, self.config.topics)
                if sweep_due:
                    self._last_sweep = time.monotonic()
                    await self.queue.sweep()
                    if self._handback_log:
                        self.logger.info(
                            "Handed back without an attempt in the last minute on %s: %s",
                            self.config.topics, dict(self._handback_log),
                        )
                        self._handback_log.clear()
            except Exception as e:
                self.logger.warning(
                    "Queue heartbeat failed (%d claims held): %s", len(held), error_text(e)
                )

    # -- one delivery --------------------------------------------------------------------------------------------
    async def _run_one(self, d: Delivery) -> None:
        key = (d.topic, d.message_id)
        cut = False
        try:
            await self._settle(d)
        except asyncio.CancelledError:
            # Our stop: stop() gives the claim back. A crash runs none of this, so its claim stays counted.
            cut = not self.running and key not in self._refunding
            raise
        except Exception as e:
            self.logger.error(
                "Unexpected error settling message %s: %s",
                d.message_id,
                error_text(e),
                exc_info=True,
            )
        finally:
            self._refunding.discard(key)
            if not cut:
                self._held.pop(key, None)
            # A hand-back or a retry sets a due time and sends no notification: an idle loop must re-read the next due time, or it
            # sleeps until the claim it was waiting on would have expired.
            if self._wake is not None:
                self._wake.set()

    async def _settle(self, d: Delivery) -> None:
        try:
            await self._settle_timed(d)
        finally:
            self._opened.pop((d.topic, d.message_id, d.attempts), None)

    async def _settle_timed(self, d: Delivery) -> None:
        """Settle ``d`` and announce the delivery as ``message.consumed``, however it ended."""
        settled = ["retry"]  # left claimed (a lost claim, a shutdown) unless a queue write below says otherwise
        why: dict[str, Any] = {}
        token = _settled.set(settled)
        why_token = _why.set(why)
        started = time.perf_counter()
        try:
            await self._settle_record(d)
        finally:
            _why.reset(why_token)
            _settled.reset(token)
            _announce_consumed(d, settled[0], started, why)

    async def _settle_record(self, d: Delivery) -> None:
        if not self.indexing:
            try:
                await self._decide(d, {})
            except ClaimLost:
                _note_end(reason="claim_lost")
                raise
            except asyncio.CancelledError:
                _note_end(reason="cancelled")
                raise
            return
        # One record delivery, one index.end (as the Redis and Kafka indexing consumers): the decision below notes on it,
        # and the line is written in the message's root, org and ids, as P8's bound_message gives the other two.
        seen: dict[str, Any] = {}
        timeline, token = timing.begin_record(None)  # ADMITTED is marked once the indexing slot is taken
        timing.note(attempt=d.attempts)
        outcome = "failed"
        try:
            outcome = await self._decide(d, seen)
        except ClaimLost:
            # Another consumer holds the row: nothing was run, acknowledged, retried or reported here. The end line says so.
            timing.note(reason="claim_lost")
            outcome = "requeued"
        except asyncio.CancelledError:
            timing.note(reason="cancelled")  # shutdown: its claim is given back by stop() and handed out again, as Redis and Kafka say it
            raise
        finally:
            timeline.mark(timing.RELEASED)
            # The row's topic and id even when the body could not be parsed, so an operator can find it.
            with log_fields(topic=d.topic, message_id=str(d.message_id)), bound_message(seen.get("parsed"), seen.get("root")):
                end = timing.end_record(timeline, token, outcome=outcome, logger=self.logger)
            why = _why.get()
            if end is not None and why is not None:
                # The class goes with the reason: that of the queue write when it is why the delivery was not settled.
                why.update(reason=end.reason, error_class=why.get("settle_class") or end.error_class)

    async def _decide(self, d: Delivery, seen: "dict[str, Any] | None" = None) -> str:
        """Process ``d`` and ack, nack or dead-letter it; returns the indexing timeline's outcome."""
        max_attempts = messaging_env.max_delivery_attempts
        if (
            d.attempts > max_attempts
        ):  # handed out past the limit (a consumer that keeps dying mid-handler)
            # The sink needs the message to find its record: without it the record stays IN_PROGRESS and recovery hands it back for ever.
            _note_end(reason="unfinished_attempts")
            parsed = await self._parse_for_sink(d)
            if parsed is not None:
                self._remember(parsed, seen)
            await self._abandon(d, parsed, "delivery attempts exhausted")
            return "failed"
        if await self._hand_back_for_precision(d):
            timing.note(disposition="retry", reason="precision_wait")
            return "requeued"
        final = d.attempts >= max_attempts
        try:
            success, terminal, parsed, err = await self._process(d, final=final, seen=seen)
        except RequeueWithoutAttempt as e:
            # Queue time, not a failure (a stage whose dependency is paused, a record whose lease stayed held): visible again after the
            # delay with the attempt this claim counted given back, so waiting never dead-letters it.
            key = (d.topic, d.message_id)
            n = self._count_handback(key)
            delay = max(
                e.delay_s if e.delay_s is not None else compute_retry_backoff_seconds(1),
                min(_handback_base_s() * 2 ** min(n - 1, 10), _HANDBACK_CAP_S),     # grows with every hand-back of this message
            )
            delay = _within_lifetime(delay)   # the pause too: a message due at the cap is claimed by then
            reason = type(e).__name__
            timing.note(code=reason, pool=getattr(e, "pool", None), end_level=e.log_level)
            self._handback_log[reason] = self._handback_log.get(reason, 0) + 1
            self.logger.debug("%s handed back without counting an attempt (%d so far, retry in %.1fs): %s", d.message_id, n, delay, error_text(e))
            if self.stage_admission is not None and e.pauses_consumer and not isinstance(e, ProgressRequeue):
                self._paused_until = max(self._paused_until, time.monotonic() + delay)     # stop claiming until the stage can run
            # A hand-back that bounds itself by a start carried in the message cannot here (the row's value is not rewritten): this broker's
            # own limit bounds it instead.
            if (e.counts_toward_backstop or bool(e.requeue_payload)) and n > _handback_limit():
                if e.give_up_label or isinstance(e, ParseAdmissionTimeout):
                    # A hand-back that names itself (a same-bytes update whose skip cannot finish), or a record that never got
                    # a parse slot, is given up on here with the reason the other brokers use, so what handles an abandoned
                    # message can tell it apart (a busy server, not a failing file).
                    timing.note(reason="backstop")
                    # Dead-lettered first, on this claim: the handler released the record lease when it handed the message
                    # back, so a claim that lapsed meanwhile may have handed the row to a consumer now running the record,
                    # and the sink must not mark it FAILED under that consumer.
                    await self._abandon(
                        d, await self._parse_for_sink(d), backstop_give_up_reason(e, n, _handback_limit()),
                        claim_first=True, user_reason=getattr(e, "give_up_user_reason", None),
                    )
                    self._handbacks.pop(key, None)  # only once the message is settled: a failed settle keeps its count
                    return "failed"
                # handed back for ever (a lease that is never freed): charged as a failure, so the delivery limit ends it
                with _queue_write("nack_failed"):
                    nacked = await self._nack(d, delay, f"handed back {n} times: {e}"[:500])
                if nacked:
                    _note_end(disposition="retry", reason="backstop")
                else:
                    _note_end(disposition="retry", reason="claim_lost")
                return "failed"
            with _queue_write("nack_failed"):
                if isinstance(e, DatabaseUnavailable | NotDueYet):
                    nacked = await self._nack_through_outage(d, delay, str(e))
                else:
                    nacked = await self._nack(d, delay, str(e), refund=True, reissue=True)
            if nacked:
                _note_settled("requeued")
                timing.note(disposition="retry")
                _default_reason("requeued")
            else:
                _note_end(disposition="retry", reason="claim_lost")
            return "requeued"
        self._handbacks.pop((d.topic, d.message_id), None)
        if success:
            try:
                acked = await self._ack(d, (seen or {}).get("ctx"))
            except Exception as e:
                # Indexed: the expired claim redelivers it and the redelivery is deduped. In a record's run its index.end says it.
                if not _note_end(disposition="retry", reason="ack_failed", exc=e):
                    raise
                return "ok"
            # A newer claim of the row (this one expired) is not this delivery's to settle.
            if acked:
                _note_settled("success")
                timing.note(disposition="ack")
            else:
                _note_end(disposition="retry", reason="claim_lost")
            return "ok"
        if terminal:
            if parsed is not None:  # otherwise _process noted the specific reason (envelope_rejected, unparseable, …)
                _note_end(reason="terminal")
            # A stale rejection is judged before the claim is written, so the claim is checked by the dead-letter write itself, first:
            # a consumer that no longer holds the row does not tell the sink about a message the new claimant is about to run.
            await self._abandon(d, parsed, err or "terminal error", claim_first=str(err).startswith("envelope rejected: stale"))
        elif final:
            _note_end(reason="attempts_exhausted")
            await self._abandon(d, parsed, err or f"failed {d.attempts} times")
        else:
            delay = (
                compute_retry_backoff_seconds(d.attempts)
                if self.indexing
                else min(_retry_base_s() * d.attempts, 30.0)
            )
            with _queue_write("nack_failed"):
                nacked = await self._nack(d, delay, err)
            in_run = _note_end(disposition="retry", reason=None if nacked else "claim_lost")
            if not in_run:  # in a record's run, its index.end says it
                self.logger.warning(
                    "Transient failure on %s (%d/%d), retrying in %.0fs",
                    d.message_id,
                    d.attempts,
                    max_attempts,
                    delay,
                )
        return "failed"

    async def _ack(self, d: Delivery, ctx: "OrgContext | None") -> bool:
        """Ack a delivery whose handler succeeded, recording its event in the inbox in the same transaction. A record that cannot be
        written does not hold the ack back: the message is acknowledged on its own, and a redelivery of it would run again."""
        group = self.config.group_id
        if not isinstance(self.inbox, PgInbox) or ctx is None or not ctx.event_id:
            await record_processed(self.inbox, group, ctx)
            return await self.queue.ack(group, d)
        try:
            return await self.inbox.record_and_ack(group, ctx, self.queue, group, d)
        except Exception as e:
            platform_events.emit("message.inbox.failed", operation="record")
            if log_once(f"inbox-ack:{group}", 30):    # the counter carries the exact count
                self.logger.warning("Could not record %s in the consumer inbox; acknowledging it alone: %s", d.message_id, type(e).__name__)
            return await self.queue.ack(group, d)

    @staticmethod
    def _remember(parsed: StreamMessage, seen: "dict[str, Any] | None") -> None:
        """The record's end line is written in this message's context and names its record."""
        if seen is not None:
            seen["parsed"] = parsed
        timing.note(record_id=parsed.payload.get("recordId"), event_type=parsed.eventType, **late_fields(parsed))
        timing.describe_record(connector=parsed.payload.get("connectorName"))

    def _count_handback(self, key: tuple[str, int]) -> int:
        """One more hand-back of this message, and how many it has had. The table is bounded: the oldest entries go first."""
        n = self._handbacks[key] = self._handbacks.get(key, 0) + 1
        if len(self._handbacks) > _HANDBACK_TABLE_MAX:
            self._handbacks.pop(next(iter(self._handbacks)))
        return n

    async def _hand_back_for_precision(self, d: Delivery) -> bool:
        """Before anything runs: an event that would write vectors of the wrong precision goes back.

        ``nack`` with a refund returns the attempt the claim counted, so nothing is spent and nothing is
        downloaded. The first hand-back of a message waits about a minute, later ones ten.
        """
        if not self.indexing or self.precision_filter is None:
            return False
        try:
            message = await self._parse_for_sink(d, record=True)
            delays = self.precision_filter.hand_back([message]) if message is not None else {}
        except ClaimLost:
            raise
        except Exception:
            self.logger.warning("Could not check %s against the embedding precision; it takes the normal path", d.message_id, exc_info=True)
            return False
        if 0 not in delays:
            return False
        key = (d.topic, d.message_id)
        n = self._count_handback(key)
        delay = delays[0] if n == 1 else delays[0] * 10
        delay = _within_lifetime(delay)
        self._handback_log["precision"] = self._handback_log.get("precision", 0) + 1
        if await self._nack(d, delay, "waiting for the embedding precision", refund=True, reissue=True):
            _note_settled("requeued")
        return True

    async def _nack_through_outage(self, d: Delivery, delay: float, error: str) -> bool:
        """The refunding nack of an outage hand-back or a message not due yet, tried again while an outage fails it. Left to expire instead, the claim
        would hand the row out again with the attempt it counted still spent, and repeated outages would dead-letter good work long
        before the hand-back backstop. The nack is conditional on this claim, as always: False (another consumer took the row once
        its claim lapsed) ends the tries."""
        wait, longest = _NACK_RETRY_S
        current: dict | None = None
        while True:
            # signed again from the last signature this made, so an outage longer than the envelope's lifetime still stores a fresh one
            current = await self._reissued(d, current) or current
            try:
                return await self._nack(d, delay, error, refund=True, reissue=True, reissued=current)
            except Exception as e:
                if not self.running or not _database_unavailable(e):
                    raise
            await asyncio.sleep(wait)
            wait = min(longest, max(wait * 2, 0.1)) if longest else 0.0

    async def _reissued(self, d: Delivery, base: "dict | None" = None) -> "dict | None":
        """The message signed again now, from ``base`` or the stored value; None when it is not renewed (see ``_nack``)."""
        mode, _ = self._opened.get((d.topic, d.message_id, d.attempts), (None, False))
        if mode == "stored":
            return None
        raw = base
        if raw is None:
            try:
                raw = decode_message(d.value)
            except Exception:
                return None
        if not isinstance(raw, dict):
            return None
        try:
            return await refresh_envelope(d.topic, raw, admitted=mode == "aged")
        except Exception as e:
            self.logger.warning("Could not renew the envelope of %s before its hand-back: %s", d.message_id, type(e).__name__)
            return None

    async def _nack(
        self, d: Delivery, delay: float, error: str, *, refund: bool = False, reissue: bool = False, reissued: "dict | None" = None
    ) -> bool:
        """Send a delivery back. A delivery this process opened renews its admission in the same statement (or stores it, when the
        write of its own failed).

        ``reissue``: store the message signed again, for a delivery handed back without an attempt, so an older consumer that
        claims it later still finds a fresh signature. Only a message that passed the age check itself is signed again; one that
        was admitted by a stored admission alone keeps the value it has (an admission must never turn into a fresh signature).
        ``reissued``: that value, already signed again by the caller (``_reissued``).
        """
        _note_settled("retry")
        mode, _ = self._opened.get((d.topic, d.message_id, d.attempts), (None, False))
        kwargs: dict[str, Any] = {}
        raw: Any = None
        if mode is not None or reissue:
            try:
                raw = decode_message(d.value)
            except Exception:
                raw = None
        message: Any = raw
        if reissue:
            fresh = reissued or await self._reissued(d)
            if fresh is not None:
                kwargs["value"] = json.dumps(fresh)
                message = fresh
        if mode is not None and isinstance(message, dict):
            stamp = await new_admission(d.topic, self.config.group_id, d.message_id, message)
            if stamp is not None:
                kwargs["admission"] = stamp
        if refund:
            self._refunding.add((d.topic, d.message_id))  # kept even if it raises: the write may have committed
        return await self.queue.nack(self.config.group_id, d, delay, error, refund=refund, **kwargs)

    async def _give_back(self, cut: list[Delivery]) -> None:
        """Give back the attempts of the claims a planned stop cut (the deliveries it cancelled and those it claimed and never started),
        visible again at once. Each nack applies only while the claim is still this one, so a row that settled first is left as it is.
        Bounded by ``RELEASE_TIMEOUT_S``: a database that is going away leaves them counted, as after a crash."""
        if not cut:
            return
        group = self.config.group_id
        try:
            async with asyncio.timeout(RELEASE_TIMEOUT_S):
                results = await asyncio.gather(
                    *(self.queue.nack(group, d, 0.0, "stopped before it finished", refund=True) for d in cut), return_exceptions=True
                )
            failed = [r for r in results if isinstance(r, BaseException)]
            cause = type(failed[0]).__name__ if failed else ""
        except TimeoutError:
            failed, cause = cut, "TimeoutError"  # a nack cut by the timeout may have committed: "may stay counted"
        if failed:
            self.logger.warning(
                "Could not give back %d of the %d claim(s) the stop cut short (%s); their attempts may stay counted",
                len(failed),
                len(cut),
                cause,
            )

    async def _open[T](self, d: Delivery, raw: dict, opener: "Callable[[bool], Coroutine[Any, Any, T]]", *, record: bool = True) -> T:
        """Open a delivery's message, judging its age only if no admission covers it, and record the admission before anything runs.

        A delivery this process already opened is admitted for every later open (the precision check, then the handler). Otherwise
        a stored admission (a MAC made with the envelope key over this message, group and row) admits it. The admission is written
        at once, so a handler that dies, a lapsed lease or a failed nack redelivers a message already known to have verified.
        A write that fails raises ``AdmissionWriteError``: the handler must not run without it, so another open tries the write again,
        and a hand-back stores the admission with it. A claim is checked when a message is first
        opened (the precision check, or the handler if there is none); a claim lost after that open, before the handler starts or while it
        runs, is not noticed (a second check would cost a write on every delivery), so the delivery stays at-least-once from there.
        """
        key = (d.topic, d.message_id, d.attempts)
        mode, written = self._opened.get(key, (None, False))
        admitted = mode is not None or await configured_admission_valid(
            d.topic, self.config.group_id, d.message_id, raw, d.admission_ms, d.admission_mac
        )
        result = await opener(admitted)
        if written or not record:
            return result
        mode = mode or ("aged" if within_lifetime(raw) else "stored")
        self._opened[key] = (mode, False)
        try:
            stamp = await new_admission(d.topic, self.config.group_id, d.message_id, raw)
            held = True if stamp is None else await self.queue.admit(self.config.group_id, d, *stamp)
        except Exception as e:
            raise AdmissionWriteError(type(e).__name__) from e
        if not held:
            # The write is conditional on this claim: False says another consumer holds the row now, and it is theirs to run. A claim
            # lost after a handler has started is still at-least-once; this stops one that was lost before it.
            self._opened.pop(key, None)
            self._handback_log["claim_lost"] = self._handback_log.get("claim_lost", 0) + 1
            raise ClaimLost(f"{d.topic}:{d.message_id}")
        self._opened[key] = (mode, True)
        return result

    async def _parse_for_sink(self, d: Delivery, *, record: bool = False) -> StreamMessage | None:
        """The message of a delivery that will not be processed, for the disposition sink; None when it cannot be read."""
        if not self.indexing:
            return None
        try:
            raw = decode_message(d.value)
            if not isinstance(raw, dict):
                return None
            return await self._open(
                d, raw, lambda admitted: open_stream_message(d.topic, raw, StreamMessage, admitted=admitted, accepted_at=d.accepted_at), record=record
            )
        except ClaimLost:
            raise
        except Exception as e:
            self.logger.warning("Could not read the exhausted message %s for its record: %s", d.message_id, error_text(e))
            return None

    async def _read_stale_for_sink(self, d: Delivery, raw: dict) -> StreamMessage | None:
        """The message of a delivery rejected only for its age, so the sink can leave the record it names in a visible terminal state.

        The age is waived for this one read and for nothing else: the signature, shape, organisation and future-time checks still
        run, nothing is processed, and no admission is written.
        """
        try:
            return await open_stream_message(d.topic, raw, StreamMessage, admitted=True)
        except Exception as e:
            self.logger.warning("Could not read the stale message %s for its record: %s", d.message_id, type(e).__name__)
            return None

    async def _abandon(
        self, d: Delivery, parsed: StreamMessage | None, reason: str, *, claim_first: bool = False, user_reason: str | None = None
    ) -> None:
        # Settled as a dead letter only once the write is made: a write that raised or lost the claim settled nothing.
        if claim_first:
            with _queue_write("dead_letter_failed"):
                dead = await self.queue.dead(self.config.group_id, d, reason)
            if dead:
                _note_settled("dead_letter")
            if not dead:
                _note_end(disposition="retry", reason="claim_lost")
                self._handback_log["claim_lost"] = self._handback_log.get("claim_lost", 0) + 1
                self.logger.info("Claim on %s was lost before it was dead-lettered; it belongs to another consumer", d.message_id)
                return
            timing.note(disposition="dead_letter")
            await notify_abandoned(
                self.disposition_sink, self.logger, parsed, reason=reason, attempts=d.attempts, user_reason=user_reason
            )
            self.logger.warning("Dead-lettered %s (%s): %s", d.message_id, describe_message(parsed), reason)
            return
        await notify_abandoned(
            self.disposition_sink,
            self.logger,
            parsed,
            reason=reason,
            attempts=d.attempts,
            user_reason=user_reason,
        )
        with _queue_write("dead_letter_failed"):
            dead = await self.queue.dead(self.config.group_id, d, reason)
        if dead:
            _note_settled("dead_letter")
        # A newer claim of the row (this one expired) is not this delivery's to settle; in a record's run its index.end says it.
        if not _note_end(**({"disposition": "dead_letter"} if dead else {"disposition": "retry", "reason": "claim_lost"})):
            # An expected outcome was logged once at INFO when the handler raised it.
            log = self.logger.info if isinstance(reason, _ExpectedOutcome) else self.logger.warning
            log("Dead-lettered %s (%s): %s", d.message_id, describe_message(parsed), reason)

    async def _process(
        self, d: Delivery, *, final: bool, seen: "dict[str, Any] | None" = None
    ) -> tuple[bool, bool, StreamMessage | None, str]:
        """(success, terminal, parsed message, error text)."""
        if self.message_handler is None:
            _note_end(reason="no_handler")
            return False, True, None, "no message handler"
        try:
            raw = decode_message(d.value)
        except json.JSONDecodeError as e:
            _note_end(reason="unparseable")
            return False, True, None, f"JSON parsing failed: {e}"
        if not isinstance(raw, dict):
            _note_end(reason="unparseable")
            return False, True, None, "message is not an object"
        parsed: StreamMessage | None = None
        root = context_from_envelope(raw)
        token = bind_context(root)
        if seen is not None:
            seen["root"] = root  # the record's end line is written in the root its lines ran in
        try:
            if self.indexing:
                try:
                    parsed = await self._open(
                        d, raw, lambda admitted: open_stream_message(d.topic, raw, StreamMessage, admitted=admitted, accepted_at=d.accepted_at)
                    )
                except AdmissionWriteError as e:
                    if _database_unavailable(e.__cause__):
                        raise e.__cause__ from e     # the outage, not the message: handed back below
                    _note_end(reason="admission_failed", exc=e.__cause__)
                    return False, False, None, f"admission could not be recorded: {e}"
                except DuplicateEnvelope:
                    timing.note(outcome="skipped", reason="duplicate_envelope")
                    return True, False, None, ""
                except EnvelopeRejected as e:
                    timing.note(reason="envelope_rejected", code=e.reason, **e.facts())
                    try:
                        await keep_stale_delete(self.disposition_sink, d.topic, raw, e)
                    except Exception as failed:
                        raise StaleDeleteNotSaved(type(failed).__name__, delay_s=compute_retry_backoff_seconds(1)) from failed
                    stale = await self._read_stale_for_sink(d, raw) if e.reason == "stale" else None
                    return False, True, stale, f"envelope rejected: {e.reason}"
                if parsed is None:
                    timing.note(reason="unparseable")
                    return False, True, None, "unparseable message"
                self._remember(parsed, seen)
                if (wait := _seconds_until_due(parsed.payload)) > 0:
                    raise NotDueYet("not due yet", delay_s=wait, log_level=logging.DEBUG)
                parsed.is_final_failure = final
                # A hand-back is a nack of the same row, so the row names the event across its retries.
                stamp_delivery_id(parsed.payload, f"{d.topic}:{d.message_id}", parsed.org_ctx)
                await self._drive_indexing(parsed, f"message:{d.message_id}")
                return True, False, parsed, ""
            try:
                opened = await self._open(
                    d, raw, lambda admitted: open_configured(
                        d.topic, raw, inbox=self.inbox, consumer=self.config.group_id, admitted=admitted, accepted_at=d.accepted_at,
                    )
                )
            except AdmissionWriteError as e:
                if _database_unavailable(e.__cause__):
                    raise e.__cause__ from e     # the outage, not the message: handed back below
                _note_end(reason="admission_failed", exc=e.__cause__)
                return False, False, None, f"admission could not be recorded: {e}"
            except DuplicateEnvelope:
                return True, False, None, ""
            except EnvelopeRejected as e:
                _note_end(reason="envelope_rejected")
                return False, True, None, f"envelope rejected: {e.reason}"
            parsed = StreamMessage(**opened.message)
            parsed.is_final_failure = final
            with bind_optional(opened.ctx):
                ok = await self.message_handler(parsed)
            if ok and seen is not None:
                seen["ctx"] = opened.ctx  # recorded in the inbox with the ack
            if not ok:
                _note_end(reason="handler_false")
            return bool(ok), False, parsed, "" if ok else "handler returned false"
        except (RequeueWithoutAttempt, ClaimLost):
            raise
        except Exception as e:
            if not _database_unavailable(e):
                expected = is_expected_outcome(e)
                terminal = (
                    MessageErrorClassifier.classify_by_exception(e)
                    == MessageErrorType.TERMINAL
                )
                # In a record's run (the indexing consumer) its index.end writes the failure once.
                if not _note_end(exc=e):
                    if expected:
                        # Expected (deleted while indexed, refused by the source): the handler
                        # already logged it once, so no traceback at error level here.
                        self.logger.info(
                            "Message %s ended as expected: %s: %s", d.message_id, type(e).__name__, e
                        )
                    else:
                        # No error text: a pydantic ValidationError quotes the payload, and the handler's own line names the failure.
                        # A failure that will be retried is a WARNING; the last attempt, or one never retried, keeps its class's level.
                        error_class.log_failure(
                            self.logger, "message.handler_failed", e, include_error_text=False,
                            level=None if final or terminal else logging.WARNING, message_id=d.message_id,
                        )
                if terminal and parsed is not None:
                    parsed.is_final_failure = True
                reason = f"{error_class.classify_error(e)}: {type(e).__name__}"  # kept in last_error: no text, as above
                return False, terminal, parsed, _ExpectedOutcome(reason) if expected else reason
            unavailable = e  # handed back below; the per-minute hand-back summary counts it, by reason
        finally:
            reset_context(token)
        first = compute_retry_backoff_seconds(1) if self.indexing else min(_retry_base_s(), 30.0)
        raise DatabaseUnavailable(f"{error_class.classify_error(unavailable)}: {type(unavailable).__name__}", delay_s=first) from unavailable

    async def _renew_leases(self) -> None:
        """Renew every held lease; a record lease the manager says is no longer ours cancels the delivery that holds it."""
        if not self._leases or self.concurrency_manager is None:
            return
        renewed = await self.concurrency_manager.renew_many(list(self._leases), self._visibility_s)
        for lease, ok in (renewed or {}).items():
            task = self._lease_tasks.get(lease)
            if not ok and task is not None:
                self._lost_leases.add(lease)
                task.cancel()

    async def _on_worker[T](self, make: "Callable[[], Coroutine[Any, Any, T]]") -> T:
        """Run a handler on the shared worker loop, as the other indexing consumers do: parsing that blocks that loop cannot then stall
        the claim heartbeat, which stays on this one. Cancelling the wait cancels the handler."""
        if self._worker is None:
            return await make()
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(make(), self._worker.start()))

    async def _drive_indexing(self, parsed: StreamMessage, fallback_key: str) -> None:
        """Run the record handler's event stream to the end; it must reach INDEXING_COMPLETE."""
        timeout = messaging_env.record_processing_timeout_for(
            parsed.payload.get("extension"), parsed.payload.get("mimeType")
        )
        org_token = push_org(ctx_of(parsed))
        # The record's lease first, tried once: a record held by a stage must not occupy a cluster slot while it waits.
        record_slot = slot = None
        claim_loop = asyncio.get_running_loop()
        # The record's progress is made on the worker loop, in the task that runs the handler (a context variable set on this
        # loop would not reach it), and handed out through this cell before the first await. It is read here only after
        # ``drain`` has ended (``drained``), so the cut is settled on this loop with a finished object.
        progress_cell: list[RecordProgress] = []
        # A cancel does not stop a drain the worker has not begun (asyncio still runs its first step): this lock settles which came first.
        start_lock = threading.Lock()
        gave_up: list[bool] = []
        drained = asyncio.Event()
        armed_budget: list[record_budget.RecordBudget] = []
        let_go: list[tuple[str, str]] = []

        async def release(held: tuple[str, str] | None) -> None:
            """Stop renewing a lease and release it, once. A cancel meanwhile is raised only after the release has finished."""
            if held is None or held in let_go:
                return
            let_go.append(held)
            self._leases.discard(held)
            self._lease_tasks.pop(held, None)
            job = spawn_in_request(self.concurrency_manager.release(*held))  # type: ignore[union-attr]  # the delivery's child: keeps its context
            interrupted = False
            while not job.done():
                try:
                    with contextlib.suppress(Exception):  # best effort: a lease not released expires with its lease time
                        await asyncio.shield(job)
                except asyncio.CancelledError:
                    interrupted = True
            if interrupted:
                raise asyncio.CancelledError

        try:
            record_slot = await self._take_record_lease(parsed, fallback_key)
            slot = await self._take_slot(parsed)
            if (timeline := timing.current_timeline()) is not None:
                timeline.mark(timing.ADMITTED)  # the wait for the slot is wait_slot_ms, not held_ms

            async def drain() -> bool:
                with start_lock:
                    if gave_up:  # the claim side already let the record go: the handler must not write it
                        return False
                    progress = new_progress()
                    progress_cell.append(progress)
                if armed_budget:
                    progress.attach(armed_budget[0])  # moves the deadline only through the owner loop's method
                begin_progress(progress)
                gen = self.message_handler(parsed)  # type: ignore[misc]
                complete = False
                # This delivery holds the record's lease (``record_slot``): writes the handler makes through the pipeline's
                # ``RecordLeases`` for this record run under it instead of waiting for a lease only this delivery could release.
                # Set in the task that runs the handler, which is on the worker loop.
                lease_scope = contextlib.ExitStack()
                if record_slot is not None:
                    lease_scope.enter_context(holding_record_lease(work_key(parsed.payload, fallback_key)))
                try:
                    async for event in gen:
                        if event.event == IndexingEvent.INDEXING_COMPLETE:
                            complete = True
                finally:
                    try:
                        await gen.aclose()
                    finally:
                        lease_scope.close()  # after the handler's cleanup, which may still write the record
                        end_progress()
                        if asyncio.get_running_loop() is claim_loop:
                            # No worker loop: the caller's finally runs before a posted callback would, and would keep the leases.
                            drained.set()
                        else:
                            with contextlib.suppress(RuntimeError):  # the claim loop closed: nothing waits for it
                                claim_loop.call_soon_threadsafe(drained.set)
                return complete

            unwind_until: list[float] = []  # the one deadline for every wait on the unwind, however many cancels interrupt it

            async def wait_drained(when: float) -> bool:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(drained.wait(), max(0.0, when - claim_loop.time()))
                return drained.is_set()

            async def wait_unwound() -> bool:
                """True once the handler's cleanup (``aclose``), which may still write the record after the attempt ended early, has
                finished. The record lease stays held and renewed until then; the slot, a capacity permit and not the write lock, is
                released at once. A handler stuck in a synchronous call keeps the record too: once the call returns, the rest of its body
                and its cleanup still write the record."""
                if drained.is_set():
                    return True
                with start_lock:
                    if not progress_cell:  # never started, and now never will: nothing can write
                        gave_up.append(True)
                        return True
                await release(slot)
                if not unwind_until:
                    unwind_until.append(claim_loop.time() + _UNWIND_WAIT_S)
                if not await wait_drained(unwind_until[0]):
                    # Said once, on the record's index.end line, which also writes the outcome it re-raises.
                    timing.note(unwind_timeout_s=_UNWIND_WAIT_S)
                    return False
                return True

            try:
                try:
                    # On the claim loop, beside the lease renewal: the handler on the worker loop grows it by posting the move here.
                    async with asyncio.timeout(timeout) as budget, record_budget.armed(budget, timeout) as armed:
                        armed_budget.append(armed)
                        complete = await self._on_worker(drain)
                except TimeoutError:
                    # Not unwound: its progress is not read while the handler may still change it, so the cut stays a counted attempt.
                    if await wait_unwound() and progress_cell and budget.expired():  # a cancel in the wait reaches the hand-back below
                        # The budget ended the attempt. After progress it resumes without a counted attempt, as on the other brokers.
                        await requeue_after_productive_cut(
                            self,
                            progress_cell[0],
                            _LeaseState(lost=record_slot is not None and record_slot in self._lost_leases),
                            fallback_key,
                        )
                    raise
            except asyncio.CancelledError:
                lost = False

                def take_loss() -> None:
                    """Our own cancel, sent because the record lease was not renewed: another delivery may own the record now."""
                    nonlocal lost
                    if record_slot is None or record_slot not in self._lost_leases:
                        return
                    lost = True
                    self._lost_leases.discard(record_slot)
                    self._leases.discard(record_slot)  # not renewed again, so it cannot cancel the delivery again
                    self._lease_tasks.pop(record_slot, None)
                    task = asyncio.current_task()
                    if task is not None:
                        _ = task.uncancel()

                take_loss()
                while True:  # the handler's cleanup may still write the record: a later cancel (stop, a lost lease) waits on, to the same bounds
                    try:
                        await wait_unwound()
                        break
                    except asyncio.CancelledError:
                        take_loss()
                take_loss()
                if lost:
                    raise RecordHeld(f"{record_slot[0]} was lost while the delivery ran; it is redone") from None  # type: ignore[index]
                raise
            if not complete:
                raise RuntimeError("handler ended without INDEXING_COMPLETE")
        finally:
            pop_org(org_token)
            cancelled: asyncio.CancelledError | None = None
            for held in (record_slot, slot):
                try:
                    await release(held)
                except asyncio.CancelledError as e:  # the other lease is released too before the cancel goes on
                    cancelled = e
            if (timeline := timing.current_timeline()) is not None:
                timeline.mark(timing.RELEASED)  # held_ms ends with the leases, not after the queue write that settles the row
            if cancelled is not None:
                raise cancelled

    async def _take_slot(self, parsed: StreamMessage) -> tuple[str, str] | None:
        """Wait for one of the ``MAX_CONCURRENT_INDEXING`` cluster-wide indexing slots (a lease row in PostgreSQL). The slot is renewed
        with the claim and expires with it, so a worker that dies frees its slot."""
        if self.concurrency_manager is None:
            return None
        pool, limit = _INDEX_POOL, max(1, messaging_env.max_concurrent_indexing)
        if self.stage_admission is not None:    # a stage's own pool, sized for every worker process
            pool, limit = self.stage_admission.lease_pool, self.stage_admission.lease_limit
        elif self.priority_lane is not None:    # the priority topic's own pool, so the backlog's claims cannot hold it up
            pool, limit = self.priority_lane.index_lease_pool, self.priority_lane.index_lease_limit
        slot = (pool, f"{self.config.client_id}:{uuid.uuid4().hex}")
        waiting: int | None = None  # the lease meter's token once the first try has not been granted
        try:
            while self.running:
                if await self.concurrency_manager.try_acquire(slot[0], slot[1], limit, self._visibility_s):
                    self._leases.add(slot)
                    if waiting is None:
                        self.lease_meter.immediate(pool)
                    return slot
                if waiting is None:
                    waiting = self.lease_meter.entered(pool)
                await asyncio.sleep(0.5)
        finally:
            if waiting is not None:
                self.lease_meter.left(waiting)  # granted, stopped or cancelled: the wait is over
        raise asyncio.CancelledError  # stopping: stop() gives the claim back, it is handed out again

    async def _take_record_lease(self, parsed: StreamMessage, fallback_key: str) -> tuple[str, str] | None:
        """``record:<id>`` (a stage job: ``record:job:<id>``, which the stage sweeper reads as proof the job is running). A stage that rewrites
        the stored record takes ``record:<id>`` too (``RecordLeases``), so a re-index and a stage never write it together. Held for the
        whole delivery and renewed with the claim. Tried once, before any cluster slot: held by another, the delivery is handed back at
        once without costing an attempt (``RecordHeld``), with a back-off that grows per message."""
        if self.concurrency_manager is None:
            return None
        pool = f"record:{work_key(parsed.payload, fallback_key)}"
        holder = f"{self.config.client_id}:{uuid.uuid4().hex}"
        if await self.concurrency_manager.try_acquire(pool, holder, 1, messaging_env.concurrency_lease_seconds):
            self._leases.add((pool, holder))
            task = asyncio.current_task()
            if task is not None:
                self._lease_tasks[(pool, holder)] = task
            return pool, holder
        raise RecordHeld(f"{pool} is held by another delivery")
