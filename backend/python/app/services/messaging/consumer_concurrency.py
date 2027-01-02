"""Shared admission and lease plumbing for the Kafka and Redis Streams
indexing consumers.

Both consumers run a worker thread with its own event loop for message
processing, and both need identical admission, lease and retry-tracking
logic — previously duplicated near-verbatim in both files.

The ``DistributedConcurrencyManager`` and ``RetryManager`` used to be safe
only on the main loop, so every call from a worker task hopped across
threads under a 5s deadline. That deadline was armed on the *worker* loop, so
a loop that stalled past it cancelled the in-flight Redis command, and
redis-py drops a connection whose command was cancelled. Both now hand out a
client per event loop (``redis_client.RedisClientRegistry``), so these
helpers call them directly and ``bridge_to_main_loop`` survives only for the
genuinely broker-bound operations each consumer still owns (XACK/XPENDING,
Kafka commit). The producers hand their own sends to the loop they were
started on, so a handler may call them from either loop.

Functions here take the consumer instance (``host``) as their first argument
and read/write its existing attributes (``running``, ``concurrency_manager``,
``retry_manager``, ``governor``, ``lease_renewer``, ``logger``,
``_distributed_log_times``) rather than being methods on a shared base class.
This keeps the fix in one place without changing either consumer's class
hierarchy or the (sometimes name-mangled) method names tests patch directly.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import math
import os
import random
import threading
import time
import types
import uuid
from collections import defaultdict
from concurrent.futures import CancelledError as FuturesCancelledError
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from app.capacity.budget_policy import Family
from app.capacity.classes import BIG_CLASSES, CostClass
from app.config import file_types
from app.core.org_context import spawn_in_request
from app.modules.parse_engine import pools as class_pools
from app.modules.parse_engine import wiring
from app.services.distributed.interface import ATTEMPT_UNIT
from app.services.llm_gateway.limiter import CrossLoopSemaphore
from app.services.messaging.config import messaging_env
from app.services.messaging.distributed_concurrency import (
    DistributedLeaseSet,
    LeaseKind,
    lease_kind,
)
from app.services.messaging.redis_errors import report_redis_error
from app.services.parsing.remote_concurrency import (
    remote_parse_concurrency,
    remote_parse_slots,
)
from app.services.resource_governor import classify, gate_pool, index_pool, parse_cost
from app.services.resource_governor.kinds import (
    EXCESS_WAIT_SECONDS,
    ParseKind,
    classify_kind,
    permit_excess_bytes,
)
from app.services.resource_governor.memory_budget import (
    kind_reservation_cost,
    shaped_cost,
)
from app.services.resource_governor.memory_domain import (
    reset_permit_covers,
    set_permit_covers,
)
from app.services.resource_governor.models import ParseTier, Pool
from app.services.resource_governor.policy import SERVICE_POOL
from app.services.resource_governor.probe import memory_domain_id
from app.services.resource_governor.shape_estimate import (  # noqa: F401 - RecordNeedsMoreMemory is read by the consumers as concurrency.RecordNeedsMoreMemory
    RecordNeedsMoreMemory,
    RecordShape,
)
from app.services.resource_governor.signals import LeaseWaitMeter, LeaseWaitReading
from app.utils.error_class import log_failure
from app.utils.loop_bridge import run_on_loop
from app.utils.request_context import reset_admitted_in, set_admitted_in
from app.utils.user_errors import WAITING_FOR_PARSING_CAPACITY

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Collection,
        Coroutine,
        Generator,
        Mapping,
    )
    from concurrent.futures import Future
    from logging import Logger

    from app.modules.indexing.record_progress import RecordProgress
    from app.modules.parse_engine.cost import CostEstimate
    from app.services.distributed.interface import (
        IDistributedLeaseManager,
        IRetryTracker,
    )
    from app.services.messaging.config import StreamMessage
    from app.services.messaging.lease import LeaseHandle, LeaseRenewer
    from app.services.resource_governor import ResourceGovernor
    from app.services.resource_governor.gate import Permit
    from app.services.resource_governor.shared_slots import SlotHold

logger = logging.getLogger(__name__)

T = TypeVar("T")

_MAIN_LOOP_OP_TIMEOUT = 5.0

# shortcut: a fixed bound on the handler's work after INDEXING_COMPLETE; make it an env setting if a deployment needs longer.
POST_INDEXING_TAIL_TIMEOUT_S = 300.0


async def finish_after_indexing_complete(event_gen: AsyncIterator[object]) -> None:
    """Run the handler's bookkeeping after INDEXING_COMPLETE to its end, outside the
    processing deadline but bounded on its own: a stalled graph call there would otherwise
    keep the message unacknowledged forever. Expiry raises TimeoutError, which takes the
    consumer's usual timeout path, so the message is redelivered."""
    async with asyncio.timeout(POST_INDEXING_TAIL_TIMEOUT_S):
        async for _event in event_gen:
            pass

# Read-ahead depth, as a multiple of the total in-flight index budget and
# clamped at both ends. Two, not four: with the index ceilings now derived per
# tier rather than at 100x a parse tier, four would prefetch more stream
# entries than a node can plausibly start before its lease on them lapses.
_PENDING_TASKS_PER_INDEX_SLOT = 2
_MIN_PENDING_INDEXING_TASKS = 64
_MAX_PENDING_INDEXING_TASKS = 256
# Read-ahead floor for a cost class whose own ceiling is derived (see
# ``_class_ceiling``): enough queued tasks to refill its gate the moment a
# permit frees, even when the pool has been braked to a couple of permits.
# (``_tier_ceiling`` has its own floor of two.)
_MIN_PENDING_PER_TIER = 8
# Tiers whose queued tasks park for the length of a heavy-parse queue. Their
# read-ahead is held to their own gate depth: a heavy record dispatched past
# that only holds a broker entry for minutes while counting against the total
# every other tier needs. Light waiters usually turn over in seconds, so they
# take the total less the bounded tiers' ceilings (``_reserve_bounded_share``).
_READ_AHEAD_BOUNDED_TIERS: frozenset[ParseTier] = frozenset({ParseTier.HEAVY})


@dataclass(frozen=True)
class StageAdmission:
    """Admission for a pipeline-stage consumer: its own permits and its own cluster lease pool.

    Stage work is bounded by its downstream (an LLM provider's rate limit, say), not by this
    node's CPU or memory, so it is sized by a fixed limit instead of a governor pool, and it
    never shares a permit or a lease with record indexing.
    """

    stage: str
    # This process's permits.
    limit: int
    # Worker processes running this stage's consumer side by side (INDEXING_UVICORN_WORKERS).
    workers: int = 1
    # A size that changes while the consumer runs (the window of the model the jobs wait on). Read at every admission.
    live_limit: Callable[[], int] | None = None

    def __post_init__(self) -> None:
        if self.limit < 1:
            raise ValueError(f"stage {self.stage!r} admission limit must be >= 1")
        if self.workers < 1:
            raise ValueError(f"stage {self.stage!r} worker count must be >= 1")

    @property
    def permits(self) -> int:
        """This process's permits now: ``live_limit`` when the size changes while the consumer runs, else ``limit``."""
        return self.limit if self.live_limit is None else max(1, self.live_limit())

    @property
    def lease_pool(self) -> str:
        return f"stage:{self.stage}"

    @property
    def lease_limit(self) -> int:
        """The cluster lease's limit. Every worker process takes the same lease, so it
        is sized for all of them, as the record indexing leases are; sized from one
        process's permits, the workers would queue on one worker's worth of leases."""
        if self.live_limit is not None:
            # The window is already the whole install's: its processes share it, they do not each get one.
            return self.permits
        return self.permits * self.workers


@dataclass(frozen=True)
class PriorityLane:
    """Admission for the consumer of the priority topic: its own caps and its own lease pools.

    The lane runs the same handler as the record consumer, but a record on it is waited for by
    a reader, so it must neither queue behind the backlog nor be able to crowd it out. It keeps
    the governor's gates (their limits still protect memory) but asks for them ahead of queued
    normal waiters, and it counts its in-flight records against these two small caps. Its
    cluster leases are pools of their own, for the same reason: the backlog holds the normal ones.
    """

    # This process's records in flight, per tier.
    heavy_limit: int
    light_limit: int
    # Worker processes running this consumer side by side (INDEXING_UVICORN_WORKERS).
    workers: int = 1

    def __post_init__(self) -> None:
        if self.heavy_limit < 1 or self.light_limit < 1:
            raise ValueError("priority lane limits must be >= 1")
        if self.workers < 1:
            raise ValueError("priority lane worker count must be >= 1")

    @property
    def limit(self) -> int:
        return self.heavy_limit + self.light_limit

    def tier_limit(self, tier: ParseTier) -> int:
        return self.heavy_limit if tier is ParseTier.HEAVY else self.light_limit

    @property
    def index_lease_pool(self) -> str:
        return "indexing:priority"

    @property
    def index_lease_limit(self) -> int:
        """Every worker process takes the same lease, so it is sized for all of them."""
        return self.limit * self.workers

    def parse_lease_pool(self, tier: ParseTier | None) -> str:
        return "parsing:light:priority" if tier is ParseTier.LIGHT else "parsing:priority"

    def parse_lease_limit(self, tier: ParseTier | None) -> int:
        return self.tier_limit(ParseTier.LIGHT if tier is ParseTier.LIGHT else ParseTier.HEAVY) * self.workers


# -- admission backlog (read-only observability) -------------------------------

# Where a spawned record can be waiting, in the order it meets them. A record is counted from the
# moment it starts waiting on one until that wait ends, so retry backoff is never counted.
PHASE_GATE = "atGate"
PHASE_LEASE = "atLease"
PHASE_DOWNLOAD = "atDownload"
PHASE_PARSE = "atParse"
_PHASES = (PHASE_GATE, PHASE_LEASE, PHASE_DOWNLOAD, PHASE_PARSE)
# One slot per tier and phase, heavy first.
_SLOT = {
    (tier, phase): index * len(_PHASES) + offset
    for index, tier in enumerate((ParseTier.HEAVY, ParseTier.LIGHT))
    for offset, phase in enumerate(_PHASES)
}
_SUM = 8


def _backlog_tier(level: "ParseTier | CostClass") -> ParseTier:
    """Under ``PARSE_ADMISSION=classes`` a heavy-format record's dispatch level is its cost class; the backlog counts
    those records in the heavy tier's slots."""
    return ParseTier.HEAVY if isinstance(level, CostClass) else level


class AdmissionBacklog:
    """Live counts of records waiting at each admission stage, per tier, and of waiters per lease pool.

    ``add``/``remove`` are O(1) and take one short lock. An optional *observer* is told about every entry and exit
    with the message concerned, so a deployment can keep a breakdown of its own; with none, the cost is one
    attribute test. An observer that raises is ignored (and reported once): it can neither lose a count nor fail
    the record that is waiting.
    """

    __slots__ = ("_lock", "_totals", "_lease_waiting", "observer", "_observer_reported", "lease_meter")

    def __init__(self, observer: Any = None) -> None:  # noqa: ANN401 - any object with entered/left
        self._lock = threading.Lock()
        self._totals = [0] * _SUM
        self._lease_waiting: dict[str, int] = {}
        self.observer = observer
        self._observer_reported = False
        # Read-only: how long records wait at the lease phase (the age of the oldest one included). Nothing here decides anything.
        self.lease_meter = LeaseWaitMeter()

    def _observed(self, call: str, tier: ParseTier, phase: str, message: Any) -> None:  # noqa: ANN401
        try:
            getattr(self.observer, call)(tier, phase, message)
        except Exception:
            if not self._observer_reported:
                self._observer_reported = True
                logging.getLogger(__name__).exception("admission backlog observer failed; its errors are ignored")

    def add(self, tier: ParseTier, phase: str, pool: str | None = None, message: Any = None) -> None:  # noqa: ANN401
        tier = _backlog_tier(tier)
        with self._lock:
            self._totals[_SLOT[tier, phase]] += 1
            if pool is not None:
                self._lease_waiting[pool] = self._lease_waiting.get(pool, 0) + 1
        if self.observer is not None:
            self._observed("entered", tier, phase, message)

    def remove(self, tier: ParseTier, phase: str, pool: str | None = None, message: Any = None) -> None:  # noqa: ANN401
        tier = _backlog_tier(tier)
        with self._lock:
            self._totals[_SLOT[tier, phase]] -= 1
            if pool is not None:
                left = self._lease_waiting.get(pool, 0) - 1
                if left > 0:
                    self._lease_waiting[pool] = left
                else:
                    self._lease_waiting.pop(pool, None)
        if self.observer is not None:
            self._observed("left", tier, phase, message)

    def totals(self) -> dict[ParseTier, dict[str, int]]:
        with self._lock:
            counts = list(self._totals)
        return {
            tier: {phase: counts[_SLOT[tier, phase]] for phase in _PHASES} for tier in (ParseTier.HEAVY, ParseTier.LIGHT)
        }

    def lease_waiting(self) -> dict[str, int]:
        with self._lock:
            return dict(self._lease_waiting)

    def reset(self) -> None:
        with self._lock:
            self._totals = [0] * _SUM
            self._lease_waiting.clear()
        self.lease_meter = LeaseWaitMeter()


@types.coroutine
def _counted(
    awaitable: "Awaitable[T]",
    backlog: "AdmissionBacklog | None",
    tier: ParseTier,
    phase: str,
    pool: str | None,
    message: "StreamMessage | None",
    token: "GateWaiterToken | None" = None,
) -> "Generator[Any, Any, T]":
    """Await *awaitable*, counting a wait only if it really has to wait.

    The awaitable runs until its first suspension before anything is counted: an acquire that is granted at once (the
    common case) never touches the backlog. Only on the transition into waiting is the count entered, and it is left
    when the wait ends however it ends (granted, timed out, cancelled or failed). Values, exceptions and cancellation
    pass through unchanged.
    """
    steps = awaitable.__await__()
    try:
        yielded = next(steps)
    except StopIteration as done:
        if token is None and phase == PHASE_LEASE:
            backlog.lease_meter.immediate(pool)  # type: ignore[union-attr]
        return done.value
    lease_token: int | None = None
    if token is not None:
        token.enter_gate()
    else:
        backlog.add(tier, phase, pool, message)  # type: ignore[union-attr]
        if phase == PHASE_LEASE:
            lease_token = backlog.lease_meter.entered(pool)  # type: ignore[union-attr]
    try:
        while True:
            try:
                sent = yield yielded
            except GeneratorExit:
                steps.close()  # type: ignore[attr-defined]
                raise
            except BaseException as error:
                yielded = steps.throw(error)  # type: ignore[attr-defined]
            else:
                yielded = steps.send(sent)  # type: ignore[attr-defined]
    except StopIteration as done:
        return done.value
    finally:
        if token is None:
            if lease_token is not None:
                backlog.lease_meter.left(lease_token)  # type: ignore[union-attr]
            backlog.remove(tier, phase, pool, message)  # type: ignore[union-attr]


class HostLeaseWait:
    """``SignalSource`` over one consumer's lease waits: reads the host's meter when asked, so a meter the host replaces is still the one read.

    ``snapshot()`` is ``None`` while the host measures nothing (a missing signal, never a wait of zero)."""

    def __init__(self, host: object) -> None:
        self._host = host

    def snapshot(self) -> LeaseWaitReading | None:
        meter = lease_meter_of(self._host)
        return None if meter is None else meter.snapshot()


def lease_meter_of(host: object) -> LeaseWaitMeter | None:
    """The meter of how long this host's records wait for a cluster lease, wherever the host keeps it: on its admission backlog, or (a
    broker with none) on the host itself. None when the host measures nothing: a missing signal, never a wait of zero."""
    backlog = getattr(host, "admission_backlog", None)
    meter = backlog.lease_meter if isinstance(backlog, AdmissionBacklog) else getattr(host, "lease_meter", None)
    return meter if isinstance(meter, LeaseWaitMeter) else None


def in_phase(
    host: object,
    phase: str,
    tier: "ParseTier | None",
    message: "StreamMessage | None",
    awaitable: "Awaitable[T]",
    *,
    pool: str | None = None,
) -> "Awaitable[T]":
    """*awaitable*, counted as waiting at *phase* for as long as it actually waits.

    A host without a backlog gets the awaitable back untouched."""
    backlog = getattr(host, "admission_backlog", None)
    if not isinstance(backlog, AdmissionBacklog):
        return awaitable
    return _counted(awaitable, backlog, tier if tier is not None else ParseTier.HEAVY, phase, pool, message)


def at_gate(token: "GateWaiterToken | None", awaitable: "Awaitable[T]") -> "Awaitable[T]":
    """*awaitable* (the index permit), with *token* entered into the gate only if it has to wait. The token leaves
    the gate in ``admit()`` or ``release()``, as before."""
    if token is None:
        return awaitable
    return _counted(awaitable, None, ParseTier.HEAVY, PHASE_GATE, None, None, token)


class LocalPermits:
    """Holders and waiters of a governor-less consumer's local index semaphore.

    Counted around the acquire and release rather than read from ``Semaphore._value``, which
    a cancelled waiter leaves wrong.
    """

    __slots__ = ("name", "in_use", "waiting")

    def __init__(self, name: str) -> None:
        self.name = name
        self.in_use = 0
        self.waiting = 0



def _lane(host: object) -> "PriorityLane | None":
    # getattr: consumers and test hosts built without the lane have no such attribute.
    return getattr(host, "priority_lane", None)


class ConcurrencyHost(Protocol):
    """Structural type for the attributes these helpers rely on."""

    logger: "Logger"
    running: bool
    main_loop: asyncio.AbstractEventLoop | None
    # Read-only so a host may hold the interface or a concrete manager.
    @property
    def concurrency_manager(self) -> "IDistributedLeaseManager | None": ...

    @property
    def retry_manager(self) -> "IRetryTracker | None": ...

    _distributed_log_times: dict[str, float]
    # Present on both indexing consumers; None unless a ResourceGovernor was
    # injected at construction time (see Phase 1 of the adaptive-concurrency
    # plan). When None, consumers fall back to the legacy per-worker-loop
    # ``asyncio.Semaphore`` pair created alongside it.
    governor: "ResourceGovernor | None"
    # Set only on pipeline-stage consumers, which never have a governor.
    stage_admission: "StageAdmission | None"
    # Set only on the consumer of the priority topic.
    priority_lane: "PriorityLane | None"
    parsing_semaphore: Any
    indexing_semaphore: Any
    # Created inside the consumer's worker thread and dropped with its loop,
    # so this is None before the thread starts and after it stops, as well as
    # whenever no concurrency_manager was injected.
    lease_renewer: "LeaseRenewer | None"
    # Tasks spawned but not yet admitted through the local indexing
    # gate/semaphore, by index tier (see GateWaiters / GateWaiterToken).
    gate_waiters: "GateWaiters"
    _futures_lock: Any


async def bridge_to_main_loop(
    host: ConcurrencyHost,
    coro: Coroutine[Any, Any, T],
    timeout: float = _MAIN_LOOP_OP_TIMEOUT,
) -> T:
    """Run ``coro`` on ``host.main_loop`` (safe when called from a worker loop)."""
    return await run_on_loop(host.main_loop, coro, timeout)


def _normalize_operation(operation: str) -> str:
    """Collapse ``<op>:record:<record_id>`` to ``<op>:record``.

    Per-record pool names are unique per record, so without this the
    throttle map would grow one entry per distinct record forever instead
    of sharing a single throttle bucket for "record lease" errors.
    """
    if ":record:" in operation:
        return operation.split(":record:", 1)[0] + ":record"
    return operation


def log_distributed_error(
    host: ConcurrencyHost, operation: str, error: Exception
) -> None:
    report_redis_error(error)
    operation = _normalize_operation(operation)
    now = time.monotonic()
    if now - host._distributed_log_times.get(operation, 0.0) >= 30.0:
        host.logger.warning(
            "Distributed concurrency %s failed; indexing remains paused: %s",
            operation,
            error,
        )
        host._distributed_log_times[operation] = now


def _backoff_delay(attempt: int, base: float, cap: float) -> float:
    """Exponential backoff with full jitter.

    Jittered because every waiter on a pool wakes from the same event — a
    fixed schedule would re-synchronise them into a thundering herd against
    the very Redis they are waiting on.
    """
    ceiling = min(cap, base * (2 ** min(attempt, 16)))
    return random.uniform(base, max(base, ceiling))


async def acquire_distributed_slot(
    host: ConcurrencyHost,
    pool: str,
    owner: str,
    limit: int,
    deadline_seconds: float | None = None,
    *,
    leases: "DistributedLeaseSet | None" = None,
) -> bool:
    """Try to acquire a distributed lease on ``pool`` for ``owner``.

    Records the lease in ``leases`` itself, and *only* when Redis actually
    granted it. This is the one place that can tell a granted lease from a
    fail-open admission — both return True — so it is the only place that can
    register one without registering the other. A caller that added the pool
    on its own would register leases Redis never issued, and the renewer would
    then get 0 back for them the moment Redis recovered and abort a record
    that was processing perfectly well under its real leases. Same reasoning
    as ``DistributedLeaseSet`` mirroring into the renewer rather than leaving
    callers to keep two structures in step.

    With ``deadline_seconds`` set, gives up (returning False) after that many
    seconds instead of waiting indefinitely — used for the per-record lease,
    which is contended only by other work on the *same* record and must not
    convoy the whole pipeline while already holding the outer indexing permit.

    Contention and failure are backed off separately, and only failure is
    budgeted. Contention is normal: the pool is full and this record waits its
    turn. A failure means Redis itself is unreachable, and retrying that
    forever is what turned a transient stall into an outage — every waiter
    re-attacking at a flat 0.5s meant load on Redis scaled with the size of
    the queue waiting on it. Once the budget is spent, ``LeaseKind`` decides:
    a capacity lease proceeds on the node-local gate alone (a bounded
    over-admission across the fleet, and exactly what
    ``DISTRIBUTED_INDEXING_CONCURRENCY=false`` does deliberately), while an
    exclusivity lease refuses, so a record is never indexed twice.
    """
    manager = host.concurrency_manager
    if manager is None:
        return True

    kind = lease_kind(pool)
    base = messaging_env.concurrency_acquire_poll_seconds
    cap = messaging_env.concurrency_acquire_max_backoff_seconds
    budget = messaging_env.concurrency_failure_budget
    start = time.monotonic()
    contention_attempt = 0
    failures = 0

    stage = getattr(host, "stage_admission", None)
    follows = stage is not None and stage.live_limit is not None and pool == stage.lease_pool

    while host.running:
        try:
            acquired = await manager.try_acquire(
                pool,
                owner,
                # A live size may have changed while this waited.
                stage.lease_limit if follows else limit,
                messaging_env.concurrency_lease_seconds,
            )
        except Exception as exc:
            failures += 1
            log_distributed_error(host, f"acquire:{pool}", exc)
            if failures >= budget:
                if kind is LeaseKind.CAPACITY:
                    host.logger.warning(
                        "Distributed %s lease unavailable after %d attempts; "
                        "continuing under node-local limits only. Cluster-wide "
                        "indexing concurrency is unenforced until Redis recovers.",
                        pool, failures,
                    )
                    # Admitted, but holding no lease — deliberately not
                    # recorded. Registering it would hand the renewer a lease
                    # Redis never issued, and the next round after Redis came
                    # back would read 0 for it and abort this record.
                    return True
                return False
            delay = _backoff_delay(failures, base, cap)
        else:
            failures = 0
            if acquired:
                host._distributed_log_times.pop(
                    _normalize_operation(f"acquire:{pool}"), None
                )
                if leases is not None:
                    leases.add(pool, owner)
                return True
            contention_attempt += 1
            delay = _backoff_delay(contention_attempt, base, cap)

        # Checked on both paths, and before sleeping. An earlier version
        # short-circuited straight back to the top on the error path, so a
        # caller's deadline was silently ignored whenever Redis was failing
        # rather than merely contended — exactly the case where the caller
        # most wants to give the permit back and let the message be retried.
        #
        # The sleep is clamped to what is left of the deadline, not just
        # gated on it: the backoff grows to concurrency_acquire_max_backoff
        # (5s) while the record lease only waits 10s, so an unclamped sleep
        # would hold the outer index permit up to half again as long as the
        # caller asked for.
        if deadline_seconds is not None:
            remaining = deadline_seconds - (time.monotonic() - start)
            if remaining <= 0:
                return False
            delay = min(delay, remaining)

        await asyncio.sleep(delay)

    return False


async def release_distributed_slot(
    host: ConcurrencyHost, pool: str, owner: str
) -> None:
    manager = host.concurrency_manager
    if manager is None:
        return
    try:
        await manager.release(pool, owner)
    except Exception as exc:
        log_distributed_error(host, f"release:{pool}", exc)


def new_lease_set(host: ConcurrencyHost) -> DistributedLeaseSet:
    """Per-message lease bookkeeping, wired to this consumer's renewer."""
    return DistributedLeaseSet(renewer=host.lease_renewer)


def start_lease_guard(
    host: ConcurrencyHost, owner: str
) -> "tuple[LeaseHandle | None, asyncio.Task[bool] | None]":
    """Watch for this owner losing its leases, without a renewal task per message.

    Returns ``(handle, waiter)``. The waiter completes only if the shared
    ``LeaseRenewer`` marks this owner's leases lost, so the caller can race it
    against the handler exactly as it raced the old per-message renewal task —
    but the actual renewing is done once for the whole process, in one
    pipelined round trip, instead of once per in-flight record.
    """
    renewer = host.lease_renewer
    if renewer is None:
        return None, None
    handle = renewer.register(owner)
    return handle, asyncio.ensure_future(handle.lost.wait())


def lease_guard_error(handle: "LeaseHandle | None") -> "LeaseLost":
    """The failure to raise when a lease guard fires."""
    reason = getattr(handle, "reason", None) or (
        "Distributed concurrency lease guard stopped"
    )
    return LeaseLost(reason)


async def clear_retry_tracking(host: ConcurrencyHost, message_id: str) -> None:
    if not host.retry_manager:
        return
    try:
        await host.retry_manager.clear(message_id)
    except Exception as e:
        # Swallowed: what this delivery settled stands; only the count is left behind.
        log_failure(host.logger, "index.retry_clear_failed", e, level=logging.WARNING, tracking_id=message_id)


async def get_retry_count(host: ConcurrencyHost, message_id: str) -> int:
    if not host.retry_manager:
        return 0
    return int(await host.retry_manager.get_count(message_id))


async def increment_retry_and_check(
    host: ConcurrencyHost, message_id: str
) -> tuple[int, bool]:
    if not host.retry_manager:
        return 0, False
    return await host.retry_manager.increment_and_check(
        message_id, messaging_env.max_delivery_attempts
    )


async def record_delivery(host: ConcurrencyHost, message_id: str) -> tuple[int, bool]:
    """``(deliveries, backstop_tripped)`` for this message, counted each time
    it is handed back without an attempt (``RequeueWithoutAttempt``).

    Zero (and never tripped) when there is no tracker or the count cannot be
    written: the backstop this feeds must never block processing because
    Redis is briefly unavailable.
    """
    if not host.retry_manager:
        return 0, False
    try:
        deliveries = int(await host.retry_manager.record_delivery(message_id))
    except Exception as exc:
        log_distributed_error(host, "record_delivery", exc)
        return 0, False
    return deliveries, deliveries >= messaging_env.redis_max_deliveries


async def clear_delivery_count(host: ConcurrencyHost, message_id: str) -> None:
    """Start the delivery count of ``message_id`` over; its failure count is kept."""
    if not host.retry_manager:
        return
    try:
        await host.retry_manager.clear_deliveries(message_id)
    except Exception as exc:
        log_distributed_error(host, "clear_deliveries", exc)


# Attempts that ended with the process (an OOM kill, a segfault) run no except
# clause, so the failure counter never sees them. A record with this many is
# given up on rather than handed to the next process to crash.
MAX_UNFINISHED_ATTEMPTS = 2
# The same limit in the units a crash is charged in (``ATTEMPT_UNIT`` per attempt it ran alone for; a crash that found the
# record among others charges less, see ``attempt_charge``). A record whose score is positive and below this is a suspect;
# one at or above it is given up on.
UNFINISHED_LIMIT = MAX_UNFINISHED_ATTEMPTS * ATTEMPT_UNIT


class _Epoch:
    """This process's epoch id and the pid it was made for (a forked worker is another process and makes its own)."""

    pid: int | None = None
    name: str = ""


def process_epoch() -> str:
    """This process's name for the records it is running: a crash is charged by who the epoch was running when it died."""
    pid = os.getpid()
    if _Epoch.pid != pid:
        _Epoch.pid, _Epoch.name = pid, uuid.uuid4().hex[:16]
    return _Epoch.name


async def unfinished_attempts(host: ConcurrencyHost, work_key: str) -> int:
    """Attempts at ``work_key`` that started and never finished; 0 when unknown."""
    if not host.retry_manager:
        return 0
    try:
        return int(await host.retry_manager.unfinished_attempts(work_key))
    except Exception as exc:
        log_distributed_error(host, "unfinished_attempts", exc)
        return 0


async def unfinished_score(host: ConcurrencyHost, work_key: str) -> int:
    """What unfinished attempts have charged ``work_key``, in ``ATTEMPT_UNIT``; 0 when unknown."""
    if not host.retry_manager:
        return 0
    try:
        return int(await host.retry_manager.unfinished_score(work_key, process_epoch()))
    except Exception as exc:
        log_distributed_error(host, "unfinished_score", exc)
        return 0


def new_attempt_token() -> str:
    """A name for one attempt, so that a finish takes back only the entries its own start wrote."""
    return uuid.uuid4().hex[:12]


async def start_charged_attempt(host: ConcurrencyHost, work_key: str, token: str = "") -> int:
    """Count an attempt at ``work_key`` as started by this process; returns the score of the unfinished ones before it.

    Called only once the record's lease (or in-process claim) is held, so a delivery waiting for a permit or a lock is
    never charged with a crash. 0 when unknown.
    """
    if not host.retry_manager:
        return 0
    try:
        return int(await host.retry_manager.start_charged_attempt(work_key, process_epoch(), token))
    except Exception as exc:
        log_distributed_error(host, "start_charged_attempt", exc)
        return 0


async def finish_charged_attempt(host: ConcurrencyHost, work_key: str, *, settled: bool, token: str = "") -> None:
    """Count the attempt ``start_charged_attempt`` began as finished; see ``IRetryTracker.finish_charged_attempt``.

    A cancel that lands here (a stop releasing a record already on its way out) does not stop the write, and the
    task ends only once the write has landed, so the stop that waits for the task does not leave a finished attempt
    counted. A second cancel while it waits (the release's, after ``RELEASE_TIMEOUT_S``) does cut the write short;
    the attempt then stays counted, as after a crash.
    """
    if not host.retry_manager:
        return
    write = spawn_in_request(_finish_charged_attempt(host, host.retry_manager, work_key, settled=settled, token=token))
    try:
        await asyncio.shield(write)
    except asyncio.CancelledError:
        await write
        raise


async def _finish_charged_attempt(
    host: ConcurrencyHost, tracker: IRetryTracker, work_key: str, *, settled: bool, token: str
) -> None:
    try:
        await tracker.finish_charged_attempt(work_key, settled=settled, epoch=process_epoch(), token=token)
    except Exception as exc:
        log_distributed_error(host, "finish_charged_attempt", exc)


# A planned stop's cut-short records unwind within this (handler cleanup, lease release, finish_attempt). One still
# unwinding after it stays counted, as after a crash, so a hung cleanup cannot hold the stop past the monitor's wait.
RELEASE_TIMEOUT_S = 10.0


class RecordTasks:
    """The worker-loop tasks running a consumer's records, so its stop can cancel the ones the drain left running and
    wait until each has unwound: its own ``finally`` finishes the attempt and leaves the message for redelivery, so
    a planned stop is not counted as a crash."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[Any]] = set()

    @contextlib.contextmanager
    def track(self) -> Generator[None, None, None]:
        """Hold the running task for the record's whole run."""
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            yield
        finally:
            self._tasks.discard(task)  # type: ignore[arg-type]

    async def _cancel_and_wait(self) -> int:
        tasks = [task for task in self._tasks if not task.done()]
        if not tasks:
            return 0
        for task in tasks:
            task.cancel()
        _, pending = await asyncio.wait(tasks, timeout=RELEASE_TIMEOUT_S)
        return len(pending)

    def release(
        self, loop: asyncio.AbstractEventLoop | None, not_done: Collection[Future[Any]], logger: Logger
    ) -> None:
        """From the stop's thread, once its drain ran out: release the records still running on ``loop``, then
        cancel the futures of any that had not started there."""
        if not not_done:
            return
        if loop is not None and loop.is_running():
            try:
                pending = asyncio.run_coroutine_threadsafe(self._cancel_and_wait(), loop).result(RELEASE_TIMEOUT_S + 1)
            except (TimeoutError, RuntimeError, FuturesCancelledError) as exc:
                logger.warning(
                    "Could not release the records the stop cut short (%s); their attempts stay counted",
                    type(exc).__name__,
                )
            else:
                if pending:
                    logger.warning(
                        "%d record(s) still unwinding %.0fs after the stop cut them short; their attempts stay counted",
                        pending,
                        RELEASE_TIMEOUT_S,
                    )
        for future in not_done:
            future.cancel()


# ---------------------------------------------------------------------------
# ResourceGovernor-backed node-local gates (Phase 1 of the adaptive-concurrency
# plan). The distributed Redis lease stays sized to the *resolved ceiling*
# (never the adaptive value) for every worker process together — the lease is
# the cluster-wide cap, the gate below is the node-local cap; see plan section
# "Phase 1 — Indexing consumers".
# ---------------------------------------------------------------------------


def effective_index_tier(
    host: ConcurrencyHost, tier: ParseTier | None
) -> ParseTier:
    """The tier whose index pool this record actually routes to.

    Normally the record's own tier. When ``MAX_CONCURRENT_INDEXING`` is too
    small to split — a total of 1 cannot be two tiers each floored at 1 —
    ``resolve_ceilings`` collapses light to zero and everything routes to
    heavy, so the operator's total holds exactly. Routing a record to a
    zero-ceiling pool would not honour it anyway: ``AdmissionGate`` admits
    into an empty pool regardless of its limit (its deadlock guard), and the
    distributed lease rejects a limit below 1 outright.

    Idempotent, so callers may resolve once at the top of a message and pass
    the result down, or re-resolve locally.
    """
    resolved = tier if tier is not None else ParseTier.HEAVY
    if isinstance(resolved, CostClass):
        # PARSE_ADMISSION=classes: a cost class is a heavy-format record's level, and routes to the heavy pool.
        return ParseTier.HEAVY
    governor = host.governor
    if (
        resolved is ParseTier.LIGHT
        and governor is not None
        and governor.ceilings.index_light == 0
    ):
        return ParseTier.HEAVY
    return resolved


def dispatch_tier(host: ConcurrencyHost, message: "StreamMessage | None") -> ParseTier:
    """The index tier a message's record will be admitted under.

    The one place the record event's own ``extension``/``mimeType`` is turned
    into a tier, so the dispatcher (which decides whether there is room to
    spawn the task), the gate-waiter token (which counts it) and the wrapper
    (which acquires the index permit) cannot disagree. Pure given the
    governor's ceilings. An unparseable envelope resolves to HEAVY -- the
    wrapper acknowledges it without ever reaching a gate.
    """
    if message is None:
        return effective_index_tier(host, ParseTier.HEAVY)
    payload = message.payload
    if wiring.classes_enabled():
        level = wiring.level_for(
            str(payload.get("extension") or ""), str(payload.get("mimeType") or ""), _payload_size(payload)
        )
        if is_light := level is ParseTier.LIGHT:
            level = effective_index_tier(host, ParseTier.LIGHT)
        # A light-format record on a host with no light budget joins the heavy pool as a small one.
        return CostClass.SMALL if is_light and level is ParseTier.HEAVY else level
    return effective_index_tier(
        host,
        classify(
            str(payload.get("extension") or ""),
            str(payload.get("mimeType") or ""),
        ),
    )


def _payload_size(payload: "Mapping[str, object]") -> int | None:
    """The size a record event carries, when it does (most say nothing: the size is learned at download)."""
    raw = payload.get("sizeInBytes")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else None


def index_ceiling(host: ConcurrencyHost, tier: ParseTier | None = None) -> int:
    """Cluster-wide indexing lease limit for *tier* when a governor is
    present, else the legacy static env var — which was never split by tier,
    so it stays a single shared limit regardless of *tier*.

    Split for the same reason ``parse_ceiling`` is, one stage further up. An
    index permit is held for the record's whole lifetime, *including* the
    time it spends queued for a parse slot, so a single shared budget lets
    the slow tier set the fast tier's throughput: a bulk PDF upload fills
    every permit with records waiting on the handful of heavy-parse slots,
    and light records that would turn over in seconds never get admitted.
    """
    if host.stage_admission is not None:
        return host.stage_admission.lease_limit
    if (lane := _lane(host)) is not None:
        return lane.index_lease_limit
    governor = host.governor
    if governor is not None:
        tier = effective_index_tier(host, tier)
        # Every worker process takes the same lease, so it is sized from the
        # budget for all of them, not from this process's share of it.
        ceilings = governor.fleet_ceilings
        if tier is ParseTier.LIGHT and messaging_env.split_index_lease_pools:
            return ceilings.index_light
        # On the shared pool this must be the *total* budget, matching what a
        # previous-build replica passes for the same pool — the Lua script
        # enforces whichever limit the caller sends.
        return (
            ceilings.index_heavy
            if messaging_env.split_index_lease_pools
            else ceilings.index
        )
    return messaging_env.max_concurrent_indexing


# The slot pool every record shares when there is no governor: the legacy
# indexing semaphore is one pool, never split by tier.
SHARED_INDEX_SLOT_POOL = "index"


def slot_pool_of_key(
    host: ConcurrencyHost, key: "tuple[str, ...]", *, tier_level: bool
) -> str:
    """The local index slot pool a fair-scheduler key's records draw from.

    With the tier level on, the key's last level is the record's dispatch
    tier (``dispatch_tier``), which already accounts for a collapsed light
    budget, so it maps straight onto the governor's per-tier pool. Without a
    governor, or without a tier level to read, every record shares one pool.
    Used to give each connector its share of the pool its records wait on
    (see ``scheduling.slot_share``).
    """
    if host.governor is None or not tier_level or not key:
        return SHARED_INDEX_SLOT_POOL
    try:
        tier = ParseTier(key[-1])
    except ValueError:
        tier = ParseTier.HEAVY
    return index_pool(effective_index_tier(host, tier)).value


def slot_pool_limit(host: ConcurrencyHost, pool: str) -> int:
    """This node's current slot limit for a pool named by ``slot_pool_of_key``.

    The governor's *current* (adaptive) limit, the same number the local gate
    admits against, so a pool the governor has shrunk is shared out at its
    shrunk size.
    """
    if host.stage_admission is not None:
        # A stage consumer's one pool is its own permits.
        return host.stage_admission.permits
    lane = _lane(host)
    if lane is not None:
        # The lane's own caps, so each org's share of them is what the share planner divides.
        if pool == Pool.INDEX_LIGHT.value:
            return lane.light_limit
        return lane.heavy_limit if pool == Pool.INDEX_HEAVY.value else lane.limit
    governor = host.governor
    if governor is None:
        return messaging_env.max_concurrent_indexing
    if pool == SHARED_INDEX_SLOT_POOL:
        return governor.limit(Pool.INDEX_HEAVY) + governor.limit(Pool.INDEX_LIGHT)
    return governor.limit(Pool(pool))


def index_lease_pool(tier: ParseTier | None) -> str:
    """Redis pool name for the cluster-wide indexing lease of *tier*.

    Heavy keeps the original ``indexing`` name so a rolling upgrade shares one
    pool with previous-build replicas. Light only moves to its own pool once
    ``INDEXING_SPLIT_LEASE_POOLS`` is on, because a previous-build replica
    admits *every* record into ``indexing`` at the full budget: while both
    builds run, a separate light pool is additive and the fleet can exceed
    MAX_CONCURRENT_INDEXING by ``index_light``.

    Off by default for one release. This costs almost nothing meanwhile — the
    per-tier split that actually prevents head-of-line blocking is the
    node-local ``INDEX_HEAVY``/``INDEX_LIGHT`` gate pair, which is per-process
    and unaffected. All this defers is the cluster-wide cap being split, so a
    light record waits only when the whole fleet budget is spent rather than
    behind heavy records specifically. Turn it on once no previous-build
    replica remains, then delete the flag.
    """
    if tier is ParseTier.LIGHT and messaging_env.split_index_lease_pools:
        return "indexing:light"
    return "indexing"


def admission_lease_pool(host: ConcurrencyHost, tier: ParseTier | None) -> str:
    """The cluster-wide lease pool this host's index permit counts against."""
    if host.stage_admission is not None:
        return host.stage_admission.lease_pool
    if (lane := _lane(host)) is not None:
        return lane.index_lease_pool
    return index_lease_pool(tier)


def index_semaphore(host: ConcurrencyHost) -> "asyncio.Semaphore | CrossLoopSemaphore":
    """The governor-less index semaphore: one that can be resized for a stage whose size follows its model's window."""
    if host.stage_admission is not None and host.stage_admission.live_limit is not None:
        return CrossLoopSemaphore(local_index_permits(host))
    return asyncio.Semaphore(local_index_permits(host))


def local_index_permits(host: ConcurrencyHost) -> int:
    """Records the legacy (governor-less) index semaphore admits at once."""
    if host.stage_admission is not None:
        return host.stage_admission.permits
    if (lane := _lane(host)) is not None:
        return lane.limit
    return messaging_env.max_concurrent_indexing


def work_key(payload: "Mapping[str, object]", fallback: str) -> str:
    """The unit of work a delivery serialises on, in-process and cluster-wide.

    A record event serialises on its record, a pipeline-stage job on its job id (two
    entries can carry one job: the original and a sweeper re-publish), anything else on
    its own message.
    """
    record_id = payload.get("recordId")
    if record_id:
        return str(record_id)
    job_id = payload.get("jobId")
    if job_id:
        return f"job:{job_id}"
    return fallback


def parse_ceiling(host: ConcurrencyHost, tier: ParseTier | None = None) -> int:
    """Cluster-wide parsing lease limit for *tier* when a governor is
    present, else the legacy static env var — which was never split by
    tier, so it stays a single shared limit regardless of *tier*.

    Light must not share the heavy ceiling: that cap is sized for Docling
    RSS, and a Jira/Slack/Markdown parse waiting on it will never occupy
    more than a handful of local LIGHT_PARSE slots, so the node-local
    gate never sees demand and stays on its floor.

    With a remote parsing service the two tiers share one cluster lease (the non-lane ``parsing``
    pool) sized to ``PARSING_SERVICE_CONCURRENCY`` itself, whatever the local CPU ceilings are, so
    the fleet-wide cap on parses in flight is that number, not twice it. The priority lane keeps its
    own tier pools and limits: an interactive parse never queues behind another tier's lease.
    """
    if (lane := _lane(host)) is not None:
        return lane.parse_lease_limit(tier)
    if (remote := remote_parse_concurrency()) is not None:
        return remote
    governor = host.governor
    if governor is not None:
        if tier is ParseTier.LIGHT:
            return governor.fleet_ceilings.light
        return governor.heavy_parse_lease_limit
    return messaging_env.max_concurrent_parsing


def parse_lease_pool(tier: ParseTier | None, host: "ConcurrencyHost | None" = None) -> str:
    """Redis pool name for the cluster-wide parsing lease of *tier*.

    Split by tier because the two ceilings differ: a light record must not
    consume one of the few heavy-parse leases a Docling PDF holds for
    minutes. The priority lane's parses count against pools of their own and keep their tier split.
    With a remote parsing service the other parses take the one ``parsing`` pool, so
    ``PARSING_SERVICE_CONCURRENCY`` caps the fleet.
    """
    lane = _lane(host) if host is not None else None
    if lane is not None:
        return lane.parse_lease_pool(tier)
    if remote_parse_concurrency() is not None:
        tier = ParseTier.HEAVY
    return "parsing:light" if tier is ParseTier.LIGHT else "parsing"


def admission_parse_lease_pool(host: ConcurrencyHost, tier: ParseTier | None) -> str:
    """The cluster lease pool a record of *tier* waits on for its parse.

    The one place that decides it: the message wrappers take the pool from here and the admission explain
    lists the pools from here, so the two cannot disagree. Without a governor every tier shares the single
    ``parsing`` pool (its limit was never split by tier); with one, the tier and the priority lane choose.
    """
    if host.governor is None:
        return "parsing"
    return parse_lease_pool(tier, host)


class GateWaiters:
    """Tasks spawned but not yet admitted through an index gate, by tier.

    One counter per index tier rather than a single shared number: a heavy
    record queued behind the few heavy-parse slots waits minutes for its
    ``INDEX_HEAVY`` permit, and while it waits it must not occupy a slot that
    a light record -- admitted through ``INDEX_LIGHT`` in milliseconds --
    could have used. With one shared counter a burst of attachments filled
    the whole read-ahead budget and stalled every page and issue behind it,
    with the light pool sitting idle (docs/indexing-service.md section 5).

    Only ``GateWaiterToken`` mutates it; readers go through ``count`` /
    ``snapshot``. Thread-safe: tokens are created on the consumer's main
    loop and admitted or released on the worker loop.
    """

    __slots__ = ("_lock", "_counts", "_retained")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # Keyed by tier; under PARSE_ADMISSION=classes also by cost class (added on first use).
        self._counts: defaultdict[ParseTier | CostClass, int] = defaultdict(int, dict.fromkeys(ParseTier, 0))
        # Of the counted tasks, those already admitted through the gate that stay counted until they end (the
        # priority lane counts records in flight). Read only to tell them from tasks that are still waiting.
        self._retained: defaultdict[ParseTier | CostClass, int] = defaultdict(int, dict.fromkeys(ParseTier, 0))

    def add(self, tier: ParseTier) -> None:
        with self._lock:
            self._counts[tier] += 1

    def remove(self, tier: ParseTier) -> None:
        with self._lock:
            self._counts[tier] -= 1

    def count(self, tier: ParseTier | CostClass | None = None) -> int:
        with self._lock:
            if tier is None:
                return sum(self._counts.values())
            return self._counts[tier]

    def snapshot(self) -> dict[ParseTier | CostClass, int]:
        with self._lock:
            return dict(self._counts)

    def retain(self, tier: ParseTier) -> None:
        with self._lock:
            self._retained[tier] += 1

    def unretain(self, tier: ParseTier) -> None:
        with self._lock:
            self._retained[tier] -= 1

    def retained_snapshot(self) -> dict[ParseTier, int]:
        with self._lock:
            return dict(self._retained)

    def view(self) -> tuple[dict[ParseTier, int], dict[ParseTier, int]]:
        """``(snapshot, retained_snapshot)`` taken together."""
        with self._lock:
            return dict(self._counts), dict(self._retained)

    def reset(self) -> None:
        """Forget every waiter. For consumer shutdown, after the worker loop
        is gone: no token can be admitted or released after that, and a
        restart must not start with phantom waiters."""
        with self._lock:
            for tier in self._counts:
                self._counts[tier] = 0
                self._retained[tier] = 0


class GateWaiterToken:
    """Tracks whether one spawned task still counts toward the dispatch
    budget's backpressure check, in its tier's bucket.

    A task counts as a "gate waiter" from the moment it's spawned (added to
    ``_active_futures``) until it is admitted through the local indexing
    gate/semaphore — the resource actually contended by every task racing
    to start, including ones still parked in retry-backoff or waiting on a
    distributed indexing lease. Once admitted, the task is doing real work
    and competing for parsing/CPU/etc. instead of queue space, so it must
    stop counting even though it stays in ``_active_futures`` until it
    finishes (that set backs shutdown draining and diagnostic logging, not
    backpressure).

    ``tier`` must be the same tier the wrapper acquires its index permit
    under -- both come from ``dispatch_tier`` -- or the budget would count a
    waiter against one gate while it queues on the other.
    """

    __slots__ = ("_host", "_tier", "_message", "_lock", "_admitted", "_released", "_in_gate", "_retained")

    def __init__(self, host: ConcurrencyHost, tier: ParseTier, message: "StreamMessage | None" = None) -> None:
        self._host = host
        self._tier = tier
        self._message = message
        # The worker loop enters the gate and admits; the done callback releases, and a cancel runs that on
        # the cancelling thread. Every transition below happens under this lock, with its counter updates, so
        # each counter moves exactly once per token whatever the order of the two sides.
        self._lock = threading.Lock()
        self._admitted = False
        self._released = False
        self._in_gate = False
        self._retained = False
        host.gate_waiters.add(tier)

    def _backlog(self) -> "AdmissionBacklog | None":
        backlog = getattr(self._host, "admission_backlog", None)
        return backlog if isinstance(backlog, AdmissionBacklog) else None

    def enter_gate(self) -> None:
        """Call just before awaiting the index permit: the record counts as waiting at the gate."""
        with self._lock:
            if self._in_gate or self._admitted or self._released:
                return
            backlog = self._backlog()
            if backlog is not None:
                self._in_gate = True
                backlog.add(self._tier, PHASE_GATE, None, self._message)

    def _leave_gate(self) -> None:
        """Caller holds the lock."""
        if self._in_gate:
            self._in_gate = False
            backlog = self._backlog()
            if backlog is not None:
                backlog.remove(self._tier, PHASE_GATE, None, self._message)

    @property
    def tier(self) -> ParseTier:
        return self._tier

    def admit(self) -> None:
        """Call once the local indexing gate/semaphore has been acquired."""
        with self._lock:
            if self._admitted or self._released:
                return
            self._leave_gate()
            if _lane(self._host) is not None:
                # The lane's cap is on records in flight, not on records waiting, so it counts
                # a record until the task ends. It is no longer waiting, which the explain needs to know.
                if not self._retained:
                    self._retained = True
                    self._host.gate_waiters.retain(self._tier)
                return
            self._admitted = True
            self._host.gate_waiters.remove(self._tier)

    def release(self) -> None:
        """Idempotent cleanup for the task's terminal state (call from the
        future-done callback). A no-op if ``admit()`` already ran — the
        waiter count was already decremented then."""
        with self._lock:
            if self._released:
                return
            self._released = True
            self._leave_gate()
            if self._retained:
                self._retained = False
                self._host.gate_waiters.unretain(self._tier)
            if not self._admitted:
                self._host.gate_waiters.remove(self._tier)


def index_gates_saturated(host: ConcurrencyHost) -> bool:
    """Whether every in-flight index permit this node can grant is already out.

    Backpressure used to count only tasks *queued* for admission, and a task
    stopped counting the moment it was admitted (``GateWaiterToken.admit``).
    That left the read loop blind to the state that actually matters: with the
    index pools full and nothing queued behind them — the steady state while a
    batch of slow records is in flight — the waiter count reads zero and the
    consumer keeps claiming messages it cannot start. Those claims are not
    free: on Redis Streams they sit in this consumer's PEL, and on Kafka they
    hold their partition.

    Without a governor there is one static semaphore and no per-pool
    occupancy to read, so this reports False and the waiter count remains the
    only signal — matching pre-governor behaviour exactly.
    """
    governor = host.governor
    # The priority lane is not held back by the backlog filling the pools: its own caps and
    # the gates' priority acquire are what bound it.
    if governor is None or _lane(host) is not None:
        return False
    return all(
        governor.gate(pool).in_use >= governor.gate(pool).limit
        for pool in (Pool.INDEX_HEAVY, Pool.INDEX_LIGHT)
    )


def downstream_read_pause(host: ConcurrencyHost, *, scoped: bool) -> float:
    """Seconds every read and dispatch must still wait out a downstream 429.

    *scoped* is a consumer with the fair scheduler, which can pass over a record: it ignores the services only one
    index tier calls (``SERVICE_POOL``), whose records ``held_downstream`` holds instead. A broker-order consumer
    cannot pass over its head, so every pause stops it.
    """
    coordinator = getattr(host, "backpressure_coordinator", None)
    if coordinator is None:
        return 0.0
    return coordinator.pause_remaining(ignoring=SERVICE_POOL.keys() if scoped else ())


def read_pausing_services(host: ConcurrencyHost, *, scoped: bool) -> list[str]:
    """The services whose pause ``downstream_read_pause`` waits for, for the log line that names them."""
    coordinator = getattr(host, "backpressure_coordinator", None)
    if coordinator is None:
        return []
    paused = coordinator.paused_services
    return sorted(paused - SERVICE_POOL.keys() if scoped else paused)


def held_pools(host: ConcurrencyHost) -> frozenset[Pool]:
    """The index pools whose records wait this turn: those of a paused service that only that tier calls.

    None on a stage consumer: its jobs take no index permit and never call such a service.
    """
    coordinator = getattr(host, "backpressure_coordinator", None)
    if coordinator is None or host.stage_admission is not None:
        return frozenset()
    return frozenset(SERVICE_POOL[name] for name in coordinator.paused_services if name in SERVICE_POOL)


def held_downstream(host: ConcurrencyHost, message: "StreamMessage", pools: frozenset[Pool]) -> bool:
    """Whether this record calls a service whose pause holds *pools*: Docling, by its heavy pool or its PDF route."""
    if not pools:
        return False
    if index_pool(dispatch_tier(host, message)) in pools:
        return True
    # shortcut: the PDF route is Docling's, the one SERVICE_POOL entry; a second tier-scoped service needs its own test
    payload = message.payload
    dispatch = file_types.labels_route(
        payload.get("extension"), payload.get("mimeType"),
        file_path=payload.get("filePath"), record_name=payload.get("recordName"),
    )
    return dispatch is not None and dispatch.route is file_types.Route.PDF


async def wait_out_held_service(
    host: ConcurrencyHost, tier: ParseTier | None, message: "StreamMessage", wait: "AdmissionWait", *, scoped: bool,
) -> None:
    """A record the dispatch could not judge calls a held service: wait that service's pause out before the parse permit.

    The dispatch judged the event's labels; a stored PDF sent with light ones is known only at START_PARSING, by its
    raised *tier*. The wait runs inside START_PARSING's own parse wait (*wait*), so the budget is paused once and the
    bound is that wait's. A pause that outlasts it hands the record back: returning would not, since a gate with room
    admits whatever the timeout.
    """
    if not scoped:  # a broker-order consumer already stops for every pause
        return
    pools = held_pools(host)
    pool = index_pool(effective_index_tier(host, tier))
    if pool not in pools or held_downstream(host, message, pools):
        return
    coordinator = host.backpressure_coordinator  # type: ignore[attr-defined]
    holding = {name for name, owner in SERVICE_POOL.items() if owner is pool}
    while (left := coordinator.pause_remaining(ignoring=coordinator.paused_services - holding)) > 0:
        if wait.remaining() <= 0:
            raise wait.timed_out("docling")
        await asyncio.sleep(min(left, wait.remaining()))


def get_gate_waiter_count(
    host: ConcurrencyHost, tier: ParseTier | None = None
) -> int:
    """Number of spawned tasks not yet admitted through the local indexing
    gate/semaphore — see ``GateWaiterToken``. All tiers unless one is named."""
    return host.gate_waiters.count(tier)


def pending_task_ceiling(host: ConcurrencyHost) -> int:
    """How many tasks waiting for local indexing-gate admission (retry
    backoff, distributed lease wait, or the gate/semaphore itself — see
    ``GateWaiterToken``) the consumer allows before pausing partition/
    stream reads (Phase 6 of the adaptive-concurrency plan).

    An explicit ``MAX_PENDING_INDEXING_TASKS`` always wins. Otherwise, with a
    governor present the cap derives from the *current* index limits — the
    adaptive values the gates admit against, not the resolved ceilings — so
    when the governor shrinks the pools (memory pressure, or a downstream
    service signalling distress) the read loops stop pulling ahead too,
    instead of queueing hundreds of tasks behind gates that now admit a
    dozen. The static ``MAX_CONCURRENT_*`` defaults baked into
    ``messaging_env.max_pending_indexing_tasks`` would either overshoot a
    small container or undershoot a large one.

    Absolutely clamped as well as derived: a queued task holds only a parsed
    envelope (the download happens after admission), but each is still an
    asyncio task on the single worker loop, and prefetching thousands of
    stream entries a node cannot start on only delays their redelivery
    elsewhere.
    """
    if (lane := _lane(host)) is not None:
        return lane.limit
    if os.getenv("MAX_PENDING_INDEXING_TASKS"):
        return messaging_env.max_pending_indexing_tasks
    governor = host.governor
    if governor is not None:
        current_index = governor.limit(Pool.INDEX_HEAVY) + governor.limit(Pool.INDEX_LIGHT)
        return max(
            _MIN_PENDING_INDEXING_TASKS,
            min(
                _MAX_PENDING_INDEXING_TASKS,
                current_index * _PENDING_TASKS_PER_INDEX_SLOT,
            ),
        )
    return messaging_env.max_pending_indexing_tasks


@dataclass(frozen=True)
class TierBudget:
    """One tier's share of the dispatch budget."""

    waiters: int
    ceiling: int

    @property
    def allows(self) -> bool:
        return self.waiters < self.ceiling


@dataclass(frozen=True)
class DispatchBudget:
    """Whether the consumer may spawn another task, and for which tier.

    Computed once per consume-loop turn from the gate-waiter counts and the
    governor's current limits; pure and cheap, so the read phase, the
    dispatch phase and the recovery paths all judge the same numbers.

    ``total_ceiling`` is ``pending_task_ceiling``: the memory/PEL bound on
    tasks queued ahead of the gates, which an explicit
    ``MAX_PENDING_INDEXING_TASKS`` pins. Each tier is bounded by it *and* by
    its own ceiling (``_tier_ceiling``), so a tier that parks its waiters for
    minutes can never take the read-ahead the other tier turns over in
    milliseconds. A tier absent from ``tiers`` does not exist on this host
    (a collapsed light budget routes every record to heavy) and is never
    allowed.
    """

    total_ceiling: int
    total_waiters: int
    tiers: "Mapping[ParseTier | CostClass, TierBudget]"

    def allows(self, tier: ParseTier | CostClass) -> bool:
        budget = self.tiers.get(tier)
        return (
            budget is not None
            and budget.allows
            and self.total_waiters < self.total_ceiling
        )

    @property
    def blocked(self) -> bool:
        """No tier may spawn another task: the signal that pauses reads."""
        return not any(self.allows(tier) for tier in self.tiers)

    @property
    def remaining(self) -> int:
        """Tasks the total still has room for, regardless of tier. Sizes
        reads on paths that dispatch in broker order (no scheduler) and the
        PEL recovery claim, where the scheduler decides the tier order."""
        return max(0, self.total_ceiling - self.total_waiters)

    def describe(self) -> str:
        parts = [
            f"{tier.value} {budget.waiters}/{budget.ceiling}"
            for tier, budget in self.tiers.items()
        ]
        parts.append(f"total {self.total_waiters}/{self.total_ceiling}")
        return ", ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": {"waiters": self.total_waiters, "ceiling": self.total_ceiling},
            "tiers": {
                tier.value: {
                    "waiters": budget.waiters,
                    "ceiling": budget.ceiling,
                    "allows": self.allows(tier),
                }
                for tier, budget in self.tiers.items()
            },
            "blocked": self.blocked,
        }


def _tier_ceiling(
    host: ConcurrencyHost,
    tier: ParseTier,
    total_ceiling: int,
    tiers_present: int,
) -> int:
    """How many tasks of *tier* may queue for its index gate.

    The total, unless the tier is one whose waiters park (heavy), there is a
    governor to size it from, and there is another tier to protect. Then
    the tier's *current* limit: one queued task per permit refills the
    gate the moment a permit frees, and anything past that only holds a
    broker entry, for the length of a heavy-parse queue, that a peer replica
    with free permits could be working on. Never below two, so a pool braked
    to one permit still has a task behind it.
    """
    if (lane := _lane(host)) is not None:
        return lane.tier_limit(wiring.as_tier(tier))
    governor = host.governor
    if isinstance(tier, CostClass):
        return _class_ceiling(governor, tier, total_ceiling)
    if (
        governor is None
        or tier not in _READ_AHEAD_BOUNDED_TIERS
        or tiers_present < 2
    ):
        return total_ceiling
    derived = governor.limit(index_pool(tier))
    floor = min(2, total_ceiling)
    return max(floor, min(total_ceiling, derived))


def _class_ceiling(governor: "ResourceGovernor | None", cls: CostClass, total_ceiling: int) -> int:
    """How many tasks of a cost class may queue for the heavy index gate (``PARSE_ADMISSION=classes``).

    Small work takes the total: it turns over in seconds and is what read-ahead is for. Big work parks for
    minutes, so it is held to its own share of the pool's limit, never the read-ahead small work needs.
    """
    if governor is None or cls not in BIG_CLASSES:
        return total_ceiling
    numbers = wiring.current_numbers()
    share = numbers.large_cap if cls is CostClass.LARGE else min(numbers.large_cap, numbers.huge_cap)
    derived = max(1, math.ceil(governor.limit(Pool.INDEX_HEAVY) * share)) * _PENDING_TASKS_PER_INDEX_SLOT
    return max(min(_MIN_PENDING_PER_TIER, total_ceiling), min(total_ceiling, derived))


def _reserve_bounded_share(
    tiers: "dict[ParseTier | CostClass, TierBudget]", total_ceiling: int
) -> "dict[ParseTier | CostClass, TierBudget]":
    """Keep each bounded tier's ceiling free of the tiers that may take the total.

    A tier may start a task only while the total has room, so light records
    that fill the whole total block heavy work even with its gate idle: light
    records hold their index slot while their file downloads from the source,
    and a slow source keeps a full light queue for minutes.
    """
    bounded = [budget.ceiling for budget in tiers.values() if budget.ceiling < total_ceiling]
    if not bounded or len(bounded) == len(tiers):
        return tiers
    room = max(1, total_ceiling - sum(bounded))
    # Light and ``small`` (classes) both take the total, so they share ``room``; each alone would refill it.
    shared = sum(budget.waiters for budget in tiers.values() if budget.ceiling >= total_ceiling)
    return {
        tier: budget
        if budget.ceiling < total_ceiling
        else TierBudget(budget.waiters, max(0, room - (shared - budget.waiters)))
        for tier, budget in tiers.items()
    }


def dispatch_budget(host: ConcurrencyHost, *, tiered: bool = True) -> DispatchBudget:
    """The budget for this turn of the consume loop.

    ``tiered=False`` collapses every tier's ceiling to the total. For the
    broker-order (no fair scheduler) paths: they cannot pass over a record to
    reach one of another tier, so a per-tier ceiling there would only stall
    the partition or PEL read behind the record at its head.
    """
    total_ceiling = pending_task_ceiling(host)
    waiters = host.gate_waiters.snapshot()
    governor = host.governor
    present: list[ParseTier | CostClass] = [
        tier
        for tier in ParseTier
        if not (
            tier is ParseTier.LIGHT
            and governor is not None
            and governor.ceilings.index_light == 0
        )
    ]
    if wiring.classes_enabled():
        # Heavy-format work is dispatched by cost class, so one class never takes the read-ahead of another.
        present = [t for t in present if t is not ParseTier.HEAVY] + list(CostClass)
    tiers = {
        tier: TierBudget(
            waiters=waiters.get(tier, 0),
            ceiling=(
                total_ceiling
                if not tiered
                else _tier_ceiling(host, tier, total_ceiling, len(present))
            ),
        )
        for tier in present
    }
    if tiered and _lane(host) is None:
        tiers = _reserve_bounded_share(tiers, total_ceiling)
    return DispatchBudget(
        total_ceiling=total_ceiling,
        total_waiters=sum(waiters.values()),
        tiers=tiers,
    )


@dataclass
class Admission:
    """A permit taken from whichever primitive granted it.

    ``_release`` is bound at acquisition time to that primitive, so callers
    never branch on governor-vs-legacy. ``released`` makes releasing
    idempotent, which both stages need: the handler drops its index permit on
    INDEXING_COMPLETE and its parse permit on PARSING_COMPLETE, both well
    before the wrapper's ``finally`` runs, and a second release would hand
    back a permit the gate never issued — admitting one more record than the
    limit allows.
    """

    _release: Callable[[], None]
    tier: ParseTier | None = None
    cost: int = 1
    released: bool = False
    # The gate's permit, for an index admission: the record's identity from admission to landing (``Permit.land``).
    permit: Permit | None = None


@dataclass
class MemoryAdmission(Admission):
    """A record's memory reservation; *exclusive* when the budget admits nothing beside it (``MemoryBudget``)."""

    exclusive: bool = False


def _priority_kwargs(host: ConcurrencyHost) -> dict[str, bool]:
    """Gate arguments of the priority lane; none for any other consumer."""
    return {"priority": True} if _lane(host) is not None else {}


async def acquire_index_slot(
    host: ConcurrencyHost,
    tier: "ParseTier | CostClass | None",
    *,
    ctx: "wiring.ClassContext | None" = None,
) -> "Admission":
    """Acquire an active-pipeline permit for *tier*, routing heavy vs. light
    through the governor when one is configured, else falling back to the
    single legacy ``indexing_semaphore`` (pre-governor behaviour).

    The tier comes from the record event's own ``extension``/``mimeType``
    rather than the handler's START_PARSING event, because this permit is
    taken before the handler runs. ``classify`` resolves anything it does not
    recognise to HEAVY, so an unclassifiable record draws on the smaller
    budget rather than the one sized for fast records.
    """
    resolved_tier = effective_index_tier(host, tier)
    governor = host.governor
    if governor is not None:
        gate = governor.gate(index_pool(resolved_tier))
        # PARSE_ADMISSION=classes: the class gate orders the waiters first (small ahead of large), the governor's
        # gate behind it keeps the limit, the brakes and the statistics.
        ordered = await wiring.order_index(governor, tier, ctx) if isinstance(tier, CostClass) else None
        # Checked, not discarded: acquire() returns False on timeout rather
        # than raising, so ignoring it would build an admission for a permit
        # the gate never issued and release it later, freeing someone else's.
        # No timeout is passed here, so False is unreachable today — the point
        # is that adding one can't silently corrupt the gate's accounting.
        try:
            permit = await gate.acquire(**_priority_kwargs(host))
        except BaseException:
            if ordered is not None:
                ordered.release()
            raise
        if permit is None:
            if ordered is not None:
                ordered.release()
            raise RuntimeError(
                f"Index admission denied for pool {index_pool(resolved_tier).value}"
            )
        admitted_at = time.monotonic()
        if ordered is not None:
            admission = Admission(
                tier=resolved_tier,
                _release=lambda: (gate.release(held_seconds=time.monotonic() - admitted_at, permit=permit), ordered.release()),
                permit=permit,
            )
            # Not a dataclass field: the class gate's permit, so the index permit can move to its class in place.
            admission.ordered = ordered  # type: ignore[attr-defined]
            return admission
        # The hold is reported with the release so the governor can judge the
        # pool's typical record by its median rather than its mean, which a
        # few very large records would drag up (policy._track_hold_time).
        return Admission(
            tier=resolved_tier,
            _release=lambda: gate.release(held_seconds=time.monotonic() - admitted_at, permit=permit),
            permit=permit,
        )

    legacy_semaphore = host.indexing_semaphore
    if legacy_semaphore is None:
        raise RuntimeError("No indexing concurrency primitive configured")
    permits = getattr(host, "local_permits", None)
    if not isinstance(permits, LocalPermits):
        permits = LocalPermits(_local_permits_name(host))
        with contextlib.suppress(AttributeError):
            host.local_permits = permits  # type: ignore[attr-defined]

    def _follow_live_size() -> None:
        if host.stage_admission is not None and isinstance(legacy_semaphore, CrossLoopSemaphore):
            legacy_semaphore.set_limit(host.stage_admission.permits)

    _follow_live_size()
    permits.waiting += 1
    try:
        await legacy_semaphore.acquire()
    finally:
        permits.waiting -= 1
    permits.in_use += 1

    def _release_local() -> None:
        permits.in_use -= 1
        # First, so a permit over a size that shrank is not handed to a job already waiting.
        _follow_live_size()
        legacy_semaphore.release()

    return Admission(tier=resolved_tier, _release=_release_local)


def release_admission(admission: "Admission | None") -> bool:
    """Hand a permit back to the primitive that granted it.

    Returns whether *this* call was the one that released it, so a caller can
    keep its own ``*_held`` bookkeeping in step. A no-op for ``None`` and for
    an already-released permit, so callers can release unconditionally from a
    ``finally`` without an extra guard.
    """
    if admission is None or admission.released:
        return False
    admission.released = True
    admission._release()
    return True


def reclass_index_slot(
    admission: "Admission | None", ctx: "wiring.ClassContext | None", size_bytes: int | None
) -> CostClass | None:
    """Move a record's index permit to the class its size now says, in place; never a requeue.

    A no-op without ``PARSE_ADMISSION=classes`` (the permit has no class gate behind it).
    """
    ordered = getattr(admission, "ordered", None)
    if admission is None or admission.released or ordered is None:
        return None
    return wiring.reclass(ordered, ctx, size_bytes)


class RequeueWithoutAttempt(Exception):
    """Hand the message back to the broker without counting a delivery attempt.

    For queue time rather than failure: a record that waited out its parse-slot budget,
    or a stage job whose dependency is paused.
    """

    # Read by ``indexing_timing.stage`` (which does not import this module): the step it ends did not fail.
    hands_back_uncounted = True
    # Whether hand-backs count toward the delivery backstop, which stops a message from
    # being handed back forever.
    counts_toward_backstop = True
    # Names the kind of hand-back in the reason the backstop gives up with (None: the admission wording).
    give_up_label: str | None = None
    # Whether the reason holds for the whole stage (a paused dependency), so a consumer that
    # can stop claiming does; False when only this message has to wait.
    pauses_consumer = True
    # What a record handed back for this says it waits for, stored as its reason while it is queued
    # (None: the generic retry text).
    queued_reason: str | None = None
    # True when the hand-back leaves the broker's delivery count alone (an uncounted hand-back otherwise starts it over).
    keeps_delivery_count = False
    # Fields the re-published message carries (None: none), for state that must outlive the hand-back on any transport.
    requeue_payload: dict[str, int | str | None] | None = None

    def __init__(self, message: str = "", *, delay_s: float | None = None, log_level: int = logging.WARNING) -> None:
        super().__init__(message)
        # How long the broker holds it before redelivery; None for the first retry backoff.
        self.delay_s = delay_s
        # The level the consumer logs the hand-back at: lower for a wake that only repeats what was already reported.
        self.log_level = log_level


# The give-up reason of a message that was never admitted (a wait for capacity each time).
NOT_ADMITTED = "without being admitted"


def backstop_give_up_reason(error: RequeueWithoutAttempt, cycles: int, backstop: int) -> str:
    """The reason a message is given up on when its hand-backs reach the delivery backstop."""
    if error.give_up_label:
        return f"{error.give_up_label}: handed back {cycles} times (backstop {backstop})"
    return f"handed back {cycles} times {NOT_ADMITTED} (backstop {backstop})"


class ProgressRequeue(RequeueWithoutAttempt):
    """A record's attempt ran out of time after embedding part of it: it resumes where it stopped.

    Not a failure and not queue time, so it is not counted as an attempt, and it does not count
    toward the delivery backstop either: what bounds it is the embedding time kept on the record.
    """

    counts_toward_backstop = False

    def __init__(self, message: str) -> None:
        super().__init__(message, delay_s=messaging_env.embed_cut_requeue_delay_seconds)


async def requeue_after_productive_cut(
    host: ConcurrencyHost,
    progress: "RecordProgress | None",
    lease_handle: "LeaseHandle | None",
    message_id: str,
) -> None:
    """Raise ``ProgressRequeue`` when the attempt's timeout ended it after progress; otherwise return.

    Called from the ``except TimeoutError`` of a consumer, after the handler has unwound. The
    decision is made here and not in the handler because only the consumer knows why the handler
    stopped: a shutdown or a lost lease cancels it too, and neither is a reason to requeue.
    """
    if progress is None:
        return
    lease_intact = lease_handle is None or not lease_handle.lost.is_set()
    counted = await progress.settle_cut(lease_intact=lease_intact, running=bool(host.running))
    if counted is None:
        raise ProgressRequeue(
            f"{message_id} ran out of time at {progress.done} of {progress.total} points and resumes"
        )


class ParseAdmissionTimeout(RequeueWithoutAttempt):
    """The wait for a parse slot ran out before the record was admitted.

    Not a processing failure: nothing was sent anywhere. The consumers
    re-queue the record without counting an attempt, so a record cannot be
    dead-lettered for having queued behind long parses.
    """

    # Read by ``user_errors`` (which cannot import this module): a wait for capacity is not a fact about the file.
    waits_for_capacity = True

    def __init__(self, pool: str, waited: float) -> None:
        super().__init__(f"no {pool} parse slot within {waited:.0f}s")
        self.pool = pool
        self.waited = waited
        self.queued_reason = WAITING_FOR_PARSING_CAPACITY


def admission_wait_in(exc: BaseException | None) -> ParseAdmissionTimeout | None:
    """The first wait for capacity in *exc*'s ``__cause__`` chain, or None: a ``ParseAdmissionTimeout``, or the
    member budget's own ``AdmissionTimeout`` (as a ``ParseAdmissionTimeout``).

    A reader that wraps every failure (``DocumentProcessingError(...) from e``, a PDF the inspection could not open)
    hides it, and the record would then fail as a bad file. One walk at the handler boundary finds it again, so the
    record goes back in line instead, as any admission wait does. Only explicit causes are followed: an error raised
    while a wait was being handled (its ``__context__``) is its own verdict, such as a fallback that found the file
    damaged."""
    from app.capacity.member_budget import AdmissionTimeout

    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen and len(seen) < 20:
        if isinstance(current, ParseAdmissionTimeout):
            return current
        if isinstance(current, AdmissionTimeout):
            return ParseAdmissionTimeout("parsing", 0.0)
        seen.add(id(current))
        current = current.__cause__
    return None


class BigAdmissionTimeout(ParseAdmissionTimeout):
    """A large or huge record's wait for its turn ran out (``PARSE_ADMISSION=classes``).

    Nothing is wrong with the record and the whole stage is not paused: it goes back to the broker, uncounted
    toward the delivery backstop, and carries ``parseEnqueuedAtMs`` so its aging starts from its first wait.
    """

    counts_toward_backstop = False
    pauses_consumer = False

    def __init__(self, pool: str, waited: float, *, parse_enqueued_at_ms: int | None = None) -> None:
        super().__init__(pool, waited)
        self.parse_enqueued_at_ms = parse_enqueued_at_ms


class MemoryAdmissionTimeout(ParseAdmissionTimeout):
    """No memory came free for a big record within the admission wait.

    Not counted toward the delivery backstop: the wait ends when the
    reservations ahead of it do, and one bigger than the whole budget runs
    once nothing else is reserved, so counting it would fail a big record only
    for being big.
    """

    counts_toward_backstop = False


class LeaseLost(RequeueWithoutAttempt, RuntimeError):
    """This worker could not renew the record's concurrency lease, so it stopped the record.

    The record did nothing wrong: the renewal missed its window because this process was
    stalled or Redis was slow. Counting it as an attempt dead-lettered healthy files when one
    stall cut several of them at once. It still counts toward the delivery backstop, so a record
    that loses its lease on every delivery is given up on.
    """

    give_up_label = "lost its concurrency lease"
    pauses_consumer = False


class RecordLeaseHeld(RequeueWithoutAttempt):
    """Something else held the record's lease past the wait: a stage, a retention
    sweep, an unexpired lease of a dead replica, a duplicate delivery, or Redis is down.

    Not counted toward the delivery backstop: a live holder can outlast every
    hand-back (a long record takes minutes), and failing the record for that would
    be worse than the wait. The lease ends with its holder or its term.
    """

    counts_toward_backstop = False


def parse_admission_wait_seconds() -> float:
    """How long a record may queue for a parse slot before it is handed back
    to the broker. Single source of truth, because
    ``stale_recovery_after_seconds`` has to reserve the same wait."""
    return messaging_env.parse_admission_wait_seconds


_PARSE_WAIT_LOG_SECONDS = 5.0


class AdmissionWait:
    """A bounded wait for parse admission, during which the record's
    processing clock is paused."""

    def __init__(self, loop: asyncio.AbstractEventLoop, bound: float) -> None:
        self._loop = loop
        self.started = loop.time()
        self._deadline = self.started + bound

    def remaining(self) -> float:
        return max(0.0, self._deadline - self._loop.time())

    def waited(self) -> float:
        return self._loop.time() - self.started

    def timed_out(self, pool: str) -> ParseAdmissionTimeout:
        return ParseAdmissionTimeout(pool, self.waited())


@contextlib.asynccontextmanager
async def parse_admission_wait(
    host: ConcurrencyHost, budget: "asyncio.Timeout | None", message_id: str
) -> "AsyncIterator[AdmissionWait]":
    """Pause *budget* (the record's ``asyncio.timeout``) while waiting for a
    parse slot, and log how long the wait was.

    Queue time is not processing time. The index tier admits twice its parse
    slots by design, so a heavy record routinely waits for a slot behind
    conversions that take many minutes; charging that wait to the record's
    processing budget timed records out -- and after three such timeouts
    dead-lettered them -- without a byte ever reaching the parsing service.
    """
    loop = asyncio.get_running_loop()
    resume_at = budget.when() if budget is not None else None
    if budget is not None:
        budget.reschedule(None)
    wait = AdmissionWait(loop, parse_admission_wait_seconds())
    try:
        yield wait
    finally:
        waited = wait.waited()
        if budget is not None and resume_at is not None:
            budget.reschedule(resume_at + waited)
        if waited >= _PARSE_WAIT_LOG_SECONDS:
            host.logger.info("%s waited %.0fs for a parse slot", message_id, waited)
        else:
            host.logger.debug("%s waited %.2fs for a parse slot", message_id, waited)


# How often a heavy parse rechecks the slots its container's workers share.
# Checking is a few local file-lock calls, and a heavy parse runs for seconds
# to minutes, so a quarter second is cheap and adds no visible latency.
HEAVY_PARSE_SLOT_POLL_SECONDS = 0.25


async def _wait_for_heavy_parse_slots(
    governor: "ResourceGovernor", cost: int, timeout: float | None
) -> "SlotHold | None":
    """The heavy-parse slots shared by this container's workers, or ``None``
    once *timeout* has passed without room."""
    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    slots = governor.try_acquire_heavy_parse_slots(cost)
    if slots is not None:
        return slots
    # Only a caller that has to wait is counted as waiting.
    with getattr(governor, "slot_wait", contextlib.nullcontext)():
        while True:
            slots = governor.try_acquire_heavy_parse_slots(cost)
            if slots is not None:
                return slots
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                await asyncio.sleep(min(HEAVY_PARSE_SLOT_POLL_SECONDS, remaining))
            else:
                await asyncio.sleep(HEAVY_PARSE_SLOT_POLL_SECONDS)


async def reserve_record_memory(
    host: ConcurrencyHost,
    tier: ParseTier | None,
    size_bytes: int | None,
    timeout: float | None = None,
    *,
    downloaded: bool = False,
    current: "Admission | None" = None,
    kind: ParseKind | None = None,
    ctx: "wiring.ClassContext | None" = None,
    shape: "RecordShape | None" = None,
) -> "Admission | None":
    """Reserve what a record too big for the governor's count limits is
    expected to hold, until it finishes; ``None`` when it needs no reservation
    or there is no governor.

    Taken before the download when the record's size is known
    (``START_DOWNLOAD``), else at ``START_PARSING`` with its content
    *downloaded* and counted while it waits; either way before the parse
    permit. *current* is a reservation taken before the download: it is kept
    when it covers the size downloaded, else given back and the larger one
    reserved (a document's ``sizeInBytes`` can be stale). With *timeout*,
    raises ``MemoryAdmissionTimeout`` instead of waiting on.

    With *shape* (a spooled record: ``shape_estimate``) the reservation also follows the measured relation of the
    reader's parse memory to the file's size and density: a size-only figure before the download, the shaped one
    after it (reserved before the first is given back), and ``RecordNeedsMoreMemory`` for a file no installation of
    this size can parse. Without it nothing changes.

    With *kind*, the reservation is the larger of the file estimate and the part of the kind's
    parent working set that the parse permit's base does not cover, so the permit takes no
    memory of its own and nothing waits for memory while it holds one.
    """
    governor = host.governor
    if governor is None:
        return current
    level = tier if isinstance(tier, CostClass) else None
    tier = wiring.as_tier(tier)
    resolved_tier = tier if tier is not None else ParseTier.HEAVY
    cost = kind_reservation_cost(resolved_tier, size_bytes, kind, governor.heavy_working_set)
    estimate = None
    exclusive = False
    if shape is not None:
        working_set = governor.heavy_working_set
        cost, estimate, exclusive = shaped_cost(
            resolved_tier, size_bytes, cost, shape,
            workers_charged=working_set is not None and working_set.source == "measured",
            budget_limit=governor.memory_budget.limit,
            refusal_memory=_refusal_memory(governor),
        )
    budget = governor.memory_budget
    info = _reservation_info(shape, size_bytes, estimate, exclusive) if shape is not None else None
    held_bytes = (size_bytes or 0) if downloaded else 0
    if shape is not None and current is not None and not current.released:
        return await _resize_reservation(budget, current, cost, info, timeout, exclusive=exclusive, held=held_bytes)
    if shape is None and current is not None and not current.released and current.cost >= cost:
        return current
    release_admission(current)
    if not cost:
        return None
    if ctx is not None:
        level = wiring.class_of(ctx, size_bytes)
    # Passed only when set: an unshaped reservation makes exactly the call it always made.
    only_alone = {"exclusive": True} if exclusive else {}
    if wiring.classes_enabled():
        # A small record's reservation (<= 1 GiB) is served ahead of the big ones queued for memory.
        reserved = await budget.reserve(
            cost, timeout, held=held_bytes, ahead=wiring.memory_goes_ahead(level, cost), **only_alone
        )
    else:
        reserved = await budget.reserve(cost, timeout, held=held_bytes, **only_alone)
    if not reserved:
        raise MemoryAdmissionTimeout("record_memory", timeout or 0.0)
    admission = MemoryAdmission(tier=tier, cost=cost, _release=lambda: None)
    _bind_reservation(budget, admission, cost, info, exclusive=exclusive)
    return admission


def _refusal_memory(governor: "ResourceGovernor") -> "tuple[int, int] | None":
    probe = getattr(governor, "refusal_memory", None)
    result = probe() if callable(probe) else None
    return result if isinstance(result, tuple) else None


def _reservation_info(
    shape: "RecordShape | None", size_bytes: int | None, estimate: Any, exclusive: bool = False  # noqa: ANN401, FBT001, FBT002
) -> dict[str, Any]:
    """What ``/health`` shows of one reservation: scalars only, nothing that names the record."""
    if estimate is None:
        return {
            "reader": shape.reader if shape is not None else None, "basis": "unshaped", "sizeBytes": size_bytes,
            "estimateBytes": None, "exclusive": exclusive,
        }
    return {
        "reader": estimate.reader, "basis": estimate.basis, "sizeBytes": size_bytes,
        "estimateBytes": estimate.tree_bytes, "exclusive": exclusive,
    }


def _bind_reservation(
    budget: Any, admission: "Admission", cost: int, info: dict[str, Any] | None, *, exclusive: bool = False  # noqa: ANN401
) -> None:
    """Make *admission* hold exactly *cost* of *budget* (alone, when *exclusive*), shown in the budget's stats until
    released."""
    token = id(admission)
    if info is not None:
        budget.track(token, {**info, "reservedBytes": cost})

    def _release() -> None:
        if info is not None:
            budget.untrack(token)
        if exclusive:
            budget.release(cost, exclusive=True)
        else:
            budget.release(cost)

    admission.cost = cost
    if isinstance(admission, MemoryAdmission):
        admission.exclusive = exclusive
    admission._release = _release


async def _resize_reservation(
    budget: Any, current: "Admission", cost: int, info: dict[str, Any] | None, timeout: float | None,  # noqa: ANN401
    *, exclusive: bool = False, held: int = 0,
) -> "Admission | None":
    """Change a held reservation to *cost* (and to *exclusive* or not) with no moment in which it holds nothing: the
    difference is reserved before anything is given back, and a smaller figure only gives back the difference (the
    download's size-only figure becomes the shaped one). When the difference does not fit now, the whole reservation
    is given back and the full figure is queued for (never held while waiting), with *held*, the downloaded content,
    counted against the budget meanwhile, as a first reservation at the parse counts it."""
    old, was_exclusive = current.cost, isinstance(current, MemoryAdmission) and current.exclusive
    if cost == old and exclusive == was_exclusive:
        _bind_reservation_info(budget, current, info)
        return current
    if cost == 0:
        release_admission(current)
        return None
    if cost > old or (exclusive and not was_exclusive):
        if budget.try_reserve(max(0, cost - old), exclusive=exclusive, own=old, own_exclusive=was_exclusive):
            # One atomic step: the old figure is part of the new one, so it is never given back first.
            budget.untrack(id(current))
            if cost < old:
                budget.release(old - cost)
            _bind_reservation(budget, current, cost, info, exclusive=exclusive)
            return current
        # Not now: holding the old figure while waiting for the rest could deadlock two records that each wait for the
        # other's share. Give everything back and queue for the full figure through the ordinary path; nothing parses
        # until it is held. A text reader's body was read into memory before START_PARSING, so it counts as held.
        release_admission(current)
        if not await budget.reserve(cost, timeout, held=held, exclusive=exclusive):
            raise MemoryAdmissionTimeout("record_memory", timeout or 0.0)
        admission = MemoryAdmission(tier=current.tier, cost=cost, _release=lambda: None)
        _bind_reservation(budget, admission, cost, info, exclusive=exclusive)
        return admission
    budget.untrack(id(current))
    budget.release(old - cost, exclusive=was_exclusive and not exclusive)
    _bind_reservation(budget, current, cost, info, exclusive=exclusive)
    return current


def _bind_reservation_info(budget: Any, admission: "Admission", info: dict[str, Any]) -> None:  # noqa: ANN401
    budget.track(id(admission), {**info, "reservedBytes": admission.cost})


async def acquire_download_slot(
    host: ConcurrencyHost,
    tier: ParseTier | None,
    timeout: float | None = None,
    *,
    ctx: "wiring.ClassContext | None" = None,
    size_bytes: int | None = None,
) -> "Admission | None":
    """Take a place among the heavy records allowed to hold downloaded content
    without a parse permit; ``None`` when the record needs none (a light
    record, or no governor).

    Taken before the download and handed back once the parse permit is held,
    so a record queued for a parse slot has not fetched its file. With
    *timeout*, raises ``ParseAdmissionTimeout`` instead of waiting on.
    """
    governor = host.governor
    # The priority lane's own cap on heavy records bounds the content it holds; sharing the
    # backlog's first-come places would put it behind records waiting minutes for a parse slot.
    if governor is None or _lane(host) is not None or effective_index_tier(host, tier) is not ParseTier.HEAVY:
        return None
    # PARSE_ADMISSION=classes: places per class, so a small record's download is not held behind big ones.
    level = wiring.class_of(ctx, size_bytes) if ctx is not None else None
    ahead = wiring.download_ahead(level) if level is not None else governor.download_ahead
    if not await ahead.acquire(timeout):
        raise ParseAdmissionTimeout("download_ahead", timeout or 0.0)
    admission = Admission(tier=ParseTier.HEAVY, _release=ahead.release)
    admission.download_class = level  # type: ignore[attr-defined]
    return admission


async def reclass_download_slot(
    admission: "Admission | None", ctx: "wiring.ClassContext | None", size_bytes: int | None, timeout: float | None
) -> "Admission | None":
    """Move a record's download place to the class its inspection now says. Returns the admission to hold from here on.

    A small PDF that inspection turns into a huge one keeps holding a place of the small pool while it waits for its
    parse slot, which blocks the next small PDF's download. A free place of the new pool is taken without waiting and the
    old one given back; when none is free the old place is given back first and the record queues for the new one (never
    waiting while holding the old). If none comes free in *timeout*, ``ParseAdmissionTimeout`` is raised.
    A no-op without ``PARSE_ADMISSION=classes`` or when the class did not change."""
    if admission is None or admission.released or ctx is None:
        return admission
    old = getattr(admission, "download_class", None)
    new = wiring.class_of(ctx, size_bytes)
    if old is None or new is old:
        return admission
    ahead = wiring.download_ahead(new)
    if ahead is wiring.download_ahead(old):
        admission.download_class = new  # type: ignore[attr-defined]  # large and huge share the big pool: the place is right
        return admission
    if await ahead.try_acquire():
        # A place of the new pool is free now: take it, then give the old one back.
        moved = Admission(tier=ParseTier.HEAVY, _release=ahead.release)
        moved.download_class = new  # type: ignore[attr-defined]
        release_admission(admission)
        return moved
    # None is free. Never wait while holding the old place: two records crossing between full pools would wait on each
    # other. Give it back, then queue for the new one through the ordinary path (its content is in hand, so the excess
    # is bounded by the records moving).
    release_admission(admission)
    if not await ahead.acquire(timeout):
        raise ParseAdmissionTimeout("download_ahead", timeout or 0.0)
    moved = Admission(tier=ParseTier.HEAVY, _release=ahead.release)
    moved.download_class = new  # type: ignore[attr-defined]
    return moved


async def acquire_parsing_slot(
    host: ConcurrencyHost,
    tier: ParseTier | None,
    size_bytes: int | None,
    timeout: float | None = None,
    kind: ParseKind | None = None,
    reserved_bytes: int = 0,
    *,
    ctx: "wiring.ClassContext | None" = None,
    spaced: bool = True,
) -> "Admission":
    """Acquire a parsing permit, routing heavy vs. light through the
    governor when one is configured, else falling back to the single legacy
    ``parsing_semaphore`` (pre-governor behaviour, cost always 1).

    A heavy parse also takes the slots this container's worker processes
    share (``ResourceGovernor.try_acquire_heavy_parse_slots``), so together
    they run no more Docling conversions than free memory holds.

    With *timeout*, raises ``ParseAdmissionTimeout`` instead of waiting on.

    *kind* and *reserved_bytes* (what the record reserved before the permit, see
    ``reserve_record_memory``) cover a caller that reserved nothing, such as the parsing route: the
    part of the kind's excess still missing is reserved here, but a permit holder never waits for
    memory longer than ``EXCESS_WAIT_SECONDS``: it gives the permit back and the caller queues again.
    """
    remote = remote_parse_concurrency()
    if remote is not None:
        # The parse runs in the parsing service, so this process's CPUs do not bound it: the
        # configured concurrency does. Memory reserved for the record and the download gates
        # were taken before this call and still apply.
        if ctx is not None:
            # PARSE_ADMISSION=classes: the remote places are ordered by class (small first, large keeps its share
            # and ages up, the priority lane ahead). EVERY remote parse takes its one place here (a light format as
            # small work), so the configured concurrency is held once: the FIFO pool below is not entered.
            est = wiring.estimate_for(ctx.extension, ctx.mime_type, size_bytes, **ctx.facts())
            return await _acquire_remote_by_class(host, tier, est, ctx, remote, timeout)
        slots = remote_parse_slots(remote)
        if not await slots.acquire(timeout, priority=_lane(host) is not None):
            raise ParseAdmissionTimeout("remote_parsing", timeout or 0.0)
        return Admission(tier=tier, cost=1, _release=slots.release)

    governor = host.governor
    if ctx is not None and governor is not None and (tier is None or tier is ParseTier.HEAVY):
        est = wiring.estimate_for(ctx.extension, ctx.mime_type, size_bytes, **ctx.facts())
        if est is not None:
            return await _acquire_parsing_slot_by_class(
                host, governor, est, ctx, size_bytes, timeout, kind, reserved_bytes
            )
    if governor is not None:
        resolved_tier = tier if tier is not None else ParseTier.HEAVY
        cost = parse_cost(resolved_tier, size_bytes)
        pool = gate_pool(resolved_tier)
        gate = governor.gate(pool)
        started = time.monotonic()
        # Only the class path passes spaced=False (a small CPU parse skips the start-rate limiter).
        unspaced = {} if spaced else {"spaced": False}
        if not await gate.acquire(cost=cost, timeout=timeout, **_priority_kwargs(host), **unspaced):
            raise ParseAdmissionTimeout(pool.value, timeout or 0.0)
        # Braked here: the parsing and Docling services, when they share this memory,
        # admit the parse without braking it again.
        if pool is not Pool.HEAVY_PARSE:
            stamp = set_admitted_in(memory_domain_id())

            def _release_light() -> None:
                gate.release(cost)
                reset_admitted_in(stamp)

            return Admission(tier=resolved_tier, cost=cost, _release=_release_light)
        try:
            slots = await _wait_for_heavy_parse_slots(
                governor,
                cost,
                None if timeout is None else timeout - (time.monotonic() - started),
            )
        except BaseException:
            gate.release(cost)
            raise
        if slots is None:
            gate.release(cost)
            raise ParseAdmissionTimeout(pool.value, timeout or 0.0)
        missing = 0
        if kind is not None:
            ws = governor.heavy_working_set
            missing = max(0, permit_excess_bytes(kind, ws.gb, ws.source, size_bytes) - reserved_bytes)
        extra = 0
        if missing:
            budget = governor.memory_budget
            try:
                got = await budget.reserve(missing, EXCESS_WAIT_SECONDS)
            except BaseException:
                slots.release()
                gate.release(cost)
                raise
            if not got:
                slots.release()
                gate.release(cost)
                raise ParseAdmissionTimeout("record_memory", EXCESS_WAIT_SECONDS)
            extra = missing
        stamp = set_admitted_in(memory_domain_id())
        covers = set_permit_covers()

        def _release() -> None:
            slots.release()
            gate.release(cost)
            if extra:
                governor.memory_budget.release(extra)
            reset_admitted_in(stamp)
            reset_permit_covers(covers)

        return Admission(tier=resolved_tier, cost=cost, _release=_release)

    legacy_semaphore = host.parsing_semaphore
    if legacy_semaphore is None:
        raise RuntimeError("No parsing concurrency primitive configured")
    try:
        await asyncio.wait_for(legacy_semaphore.acquire(), timeout=timeout)
    except TimeoutError:
        raise ParseAdmissionTimeout("parsing", timeout or 0.0) from None
    return Admission(cost=1, _release=legacy_semaphore.release)




async def _acquire_remote_by_class(
    host: ConcurrencyHost,
    tier: ParseTier | None,
    est: "CostEstimate | None",
    ctx: "wiring.ClassContext",
    remote: int,
    timeout: float | None,
) -> "Admission":
    """A remote parse's place, ordered by class over ``PARSING_SERVICE_CONCURRENCY`` places. A record with no heavy-format
    estimate (a light format) is small work."""
    from app.modules.parse_engine.budget_port import AdmissionTimeout
    from app.modules.parse_engine.class_gate import GateRequest

    await wiring.refresh_numbers()
    gate = wiring.remote_gate(remote)
    if est is not None:
        request = wiring.request_for(ctx, est, family=Family.PARSE, cpu=1, tokens=1)
    else:
        request = GateRequest(
            cls=CostClass.SMALL, family=Family.PARSE, cpu=1, tokens=1, org=ctx.org, priority=ctx.priority,
            first_seen_s=ctx.first_seen_s(),
        )
    request = dataclasses.replace(request, mem_bytes=0, priority=request.priority or _lane(host) is not None)
    started = time.monotonic()
    cls = est.cls if est is not None else CostClass.SMALL
    big = cls in BIG_CLASSES
    if big:
        bound = wiring.big_wait_seconds()
        timeout = bound if timeout is None else min(timeout, bound)
    try:
        ticket = await gate.acquire(request, deadline_s=timeout, cancel=wiring.NEVER)
    except AdmissionTimeout:
        waited = time.monotonic() - started
        if big:
            raise BigAdmissionTimeout(
                "remote_parsing", waited, parse_enqueued_at_ms=ctx.first_seen_ms or int(time.time() * 1000 - waited * 1000)
            ) from None
        raise ParseAdmissionTimeout("remote_parsing", waited) from None
    class_pools.set_class(cls, est.est_seconds if est is not None else None)  # the embedding request reads it
    return Admission(tier=tier, cost=1, _release=ticket.release)


async def _acquire_parsing_slot_by_class(
    host: ConcurrencyHost,
    governor: "ResourceGovernor",
    est: "CostEstimate",
    ctx: "wiring.ClassContext",
    size_bytes: int | None,
    timeout: float | None,
    kind: ParseKind | None,
    reserved_bytes: int,
) -> "Admission":
    """The parse permit of a heavy-format record under ``PARSE_ADMISSION=classes``.

    * A small PDF that Docling converts queues for a Docling permit and takes no CPU parse slot: it never
      waits behind a large layout parse, and the Docling service reserves the conversion itself.
    * Every other parse is a CPU step. The class gate orders it (small ahead of large, org round-robin in big)
      and, with the member budget on, reserves its token once; the governor's gate, the shared heavy slots
      and the memory excess behind it are the legacy ones. The parse pool adopts the permit through
      ``class_pools.parse_scope``, so the step is reserved exactly once.
    """
    from app.capacity.runtime import member_budget
    from app.modules.parse_engine.budget_port import AdmissionTimeout
    from app.modules.parse_engine.class_gate import route_gate

    await wiring.refresh_numbers()
    budget = member_budget()
    cpu_gate = wiring.parse_gate(governor, budget)
    gate = route_gate(est, cpu_gate, wiring.docling_gate(governor))
    cost = 1 if est.needs_docling_permit else parse_cost(ParseTier.HEAVY, size_bytes)  # in the pool's own unit
    request = wiring.request_for(
        ctx, est, family=None if est.needs_docling_permit else Family.PARSE, cpu=cost, tokens=1
    )
    request = dataclasses.replace(request, mem_bytes=0)  # memory is admitted by the record reservation (the governor's budget)
    started = time.monotonic()
    big = est.cls in BIG_CLASSES
    if big:
        # A big record waits at most PARSE_BIG_WAIT_SECONDS for its turn (at the class gate and the governor's gate
        # together), then goes back to the broker uncounted and keeps its first-wait time.
        bound = wiring.big_wait_seconds()
        timeout = bound if timeout is None else min(timeout, bound)

    def _handed_back(pool: str) -> ParseAdmissionTimeout:
        waited = time.monotonic() - started
        if big:
            return BigAdmissionTimeout(
                pool, waited, parse_enqueued_at_ms=ctx.first_seen_ms or int(time.time() * 1000 - waited * 1000)
            )
        return ParseAdmissionTimeout(pool, waited)

    try:
        ticket = await gate.acquire(request, deadline_s=timeout, cancel=wiring.NEVER)
    except AdmissionTimeout:
        raise _handed_back(gate.name) from None
    inner: Admission | None = None
    if not est.needs_docling_permit:
        try:
            # What is left of the wait goes to the governor's own gate behind the class gate.
            inner = await acquire_parsing_slot(
                host, ParseTier.HEAVY, size_bytes,
                None if timeout is None else max(0.0, timeout - (time.monotonic() - started)),
                kind, reserved_bytes,
                # A small parse is light: the heavy start-rate limiter exists to space memory-heavy starts.
                spaced=est.cls is not CostClass.SMALL,
            )
        except ParseAdmissionTimeout as exc:
            ticket.release()
            if big:
                raise _handed_back(exc.pool) from None
            raise
        except BaseException:
            ticket.release()
            raise
    class_pools.set_class(est.cls, est.est_seconds)  # downstream (the embedding request) reads it; it ends with the task
    undo = class_pools.enter_permit(ticket if not est.needs_docling_permit else None)

    def _release() -> None:
        undo()
        if inner is not None:
            release_admission(inner)
        ticket.release()

    admission = Admission(tier=ParseTier.HEAVY, cost=1, _release=_release)
    admission.ordered = ticket  # type: ignore[attr-defined]
    return admission


def report_memory_incident_if_applicable(
    host: ConcurrencyHost, message_id: str, error: BaseException
) -> None:
    """Feed a real in-process allocation failure into the governor's fast
    incident path (``ResourceGovernor.report_memory_incident``) instead of
    waiting for the next periodic sample to notice the pressure it already
    caused.

    A cgroup OOM-kill usually SIGKILLs the process outright rather than
    raising ``MemoryError`` (that's what the ``BrokenProcessPool`` handlers
    in ``pdf_rasterizer``/``docling_processor`` are for), but some
    allocations still fail with a catchable ``MemoryError`` first — this is
    a cheap, unconditional backstop for that case.
    """
    if host.governor is None or not isinstance(error, MemoryError):
        return
    host.governor.report_memory_incident(f"MemoryError processing {message_id}")


def class_context(host: ConcurrencyHost, payload: "Mapping[str, Any] | None") -> "wiring.ClassContext | None":
    """The class context of a record event under ``PARSE_ADMISSION=classes``; ``None`` (the legacy path) otherwise."""
    return wiring.class_context(payload, priority=_lane(host) is not None)


def class_kwargs(ctx: "wiring.ClassContext | None", **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    """Keyword arguments of the admission calls that only the class path takes: none when classes are off."""
    return {} if ctx is None else {"ctx": ctx, **extra}


def first_admission_kwargs(error: BaseException) -> dict[str, Any]:
    """What the requeue of a hand-back adds: ``parse_enqueued_at_ms`` for a big record that waited out its turn, and the
    ``requeue_payload`` the error names (an outage's start); nothing for any other hand-back, so their requeue is unchanged."""
    out: dict[str, Any] = {}
    at = getattr(error, "parse_enqueued_at_ms", None) if isinstance(error, BigAdmissionTimeout) else None
    if at:
        out["parse_enqueued_at_ms"] = at
    carried = getattr(error, "requeue_payload", None)
    if carried:
        out["extra_payload"] = dict(carried)
    return out


def record_shape(payload: "dict[str, Any] | None", data: Any, stage: str) -> RecordShape:  # noqa: ANN401 - PipelineEventData
    """What a reservation is shaped by: the reader the event names (the handler's own dispatch), else the one the
    record's labels select; and, after the download, whether the body is a spool file and its scanned density."""
    reader = getattr(data, "reader", None)
    if reader is None:
        body = payload or {}
        reader = file_types.parse_format(body.get("mimeType"), body.get("extension"))
    return RecordShape(
        reader, stage, bool(getattr(data, "spooled", False)), getattr(data, "density", None),
        getattr(data, "scan_reason", None),
    )


def record_parse_kind(payload: "dict[str, Any] | None") -> ParseKind:
    """The kind of a record from its own ``extension`` and ``mimeType``; anything else is ``UNKNOWN``."""
    data = payload or {}
    return classify_kind(data.get("extension"), data.get("mimeType"))


def _local_permits_name(host: ConcurrencyHost) -> str:
    return host.stage_admission.stage if host.stage_admission is not None else "legacy"


def _read_paused_for_admission(host: object) -> bool:
    probe = getattr(host, "read_paused_for_admission", None)
    return bool(probe()) if callable(probe) else False


def consumer_id(host: object) -> str | None:
    """The prefix of this consumer's lease owners (``<id>:<message id>:<uuid>``)."""
    value = getattr(host, "consumer_name", None) or getattr(host, "_consumer_instance_id", None)
    return value if isinstance(value, str) else None


def _lease_pools(host: ConcurrencyHost) -> dict[str, int]:
    """Every cluster lease pool this consumer takes, with the limit it asks for."""
    if host.concurrency_manager is None:
        return {}
    pools: dict[str, int] = {}
    if host.stage_admission is not None:
        pools[host.stage_admission.lease_pool] = host.stage_admission.lease_limit
        return pools
    for tier in ParseTier:
        pools[admission_lease_pool(host, tier)] = index_ceiling(host, tier)
        pools[admission_parse_lease_pool(host, tier)] = parse_ceiling(host, tier)
    return pools


def admission_explain(host: ConcurrencyHost) -> dict[str, Any]:
    """Why this consumer is, or is not, admitting records: read-only, no I/O, never awaits.

    Safe from any thread. It carries counts only: nothing that identifies a message or who sent it.
    """
    backlog = getattr(host, "admission_backlog", None)
    if isinstance(backlog, AdmissionBacklog):
        totals = backlog.totals()
        lease_waiting = backlog.lease_waiting()
    else:
        totals = {tier: dict.fromkeys(_PHASES, 0) for tier in (ParseTier.HEAVY, ParseTier.LIGHT)}
        lease_waiting = {}
    waiters, retained = host.gate_waiters.view()
    tiers = {
        tier.value: {
            **totals[tier],
            # Spawned and neither at the gate nor already through it: waiting in back-off, for a lease or its turn.
            "buffered": max(0, waiters.get(tier, 0) - totals[tier][PHASE_GATE] - retained.get(tier, 0)),
        }
        for tier in (ParseTier.HEAVY, ParseTier.LIGHT)
    }
    coordinator = getattr(host, "backpressure_coordinator", None)
    paused: list[str] = []
    held: list[str] = []
    remaining = reads_held = 0.0
    if coordinator is not None:
        # Raw: every signalled pause. `downstream` is whether reads wait (a Docling pause on a fair consumer holds
        # only `heldPools`' records), so `downstream: false` beside a non-zero `pauseRemainingSec` is expected.
        remaining = coordinator.pause_remaining()
        paused = sorted(coordinator.paused_services)
        held = sorted(pool.value for pool in held_pools(host))
        probe = getattr(host, "downstream_read_pause", None)
        reads_held = probe() if callable(probe) else remaining
    explain: dict[str, Any] = {
        "v": 2,
        "consumerId": consumer_id(host),
        "readPause": {
            "admission": _read_paused_for_admission(host),
            "downstream": reads_held > 0.0,
            "pauseRemainingSec": remaining,
            "pausedServices": paused,
            "heldPools": held,
        },
        "leases": {
            pool: {"limit": limit, "waiting": lease_waiting.get(pool, 0)}
            for pool, limit in _lease_pools(host).items()
        },
        "suspectsWaiting": int(getattr(host, "_suspects_waiting", 0)),
        "backlog": {"tiers": tiers},
    }
    dispatch = getattr(host, "dispatch_stats", None)
    if callable(dispatch):
        explain["dispatch"] = dispatch()
    lane = _lane(host)
    if lane is not None:
        explain["priority"] = {
            tier.value: {
                "inFlight": waiters.get(tier, 0),
                "limit": lane.tier_limit(tier),
                # Records of this tier waiting for an index permit. Records the cap holds back are not read yet, so not counted.
                "gateWaiting": totals[tier][PHASE_GATE],
            }
            for tier in (ParseTier.HEAVY, ParseTier.LIGHT)
        }
    permits = getattr(host, "local_permits", None)
    if host.governor is None and not isinstance(permits, LocalPermits):
        # Nothing has waited yet; a governor-less consumer still admits through its local permits.
        permits = LocalPermits(_local_permits_name(host))
    if isinstance(permits, LocalPermits):
        explain["localPermits"] = {
            "name": permits.name,
            "limit": local_index_permits(host),
            "inUse": permits.in_use,
            "waiting": permits.waiting,
        }
    return explain
