"""Vector store traffic lanes, and what the store's answers say about its health.

Two kinds of traffic share one vector store. Searches answer a person who is
waiting (chat, search, agent runs). Indexing writes points, resyncs scope
fields, sweeps stray points and runs its own entity searches, all of which can
wait. When the store slows down (a disk-bound Qdrant), indexing keeps every
connection it has busy and the searches queue behind it until they time out.

Each process wraps its provider for one lane (``VectorDBProviderFactory``): the
query service and the agent harness for ``SEARCH``, the indexing service for
``INDEXING``. A lane is a process-wide ``CrossLoopSemaphore`` (a process can run
more than one event loop), so the indexing process cannot have
more vector calls in flight than its lane allows, whatever its index pools
admit, and the search lane is a separate budget in a separate process that
indexing cannot take.

Every governed call also reports the store's health to the resource governor
(``resource_governor/feedback.py``), for every provider through the same rule:
a transient failure (``transient_failure_kind``: the provider's own
``transient_search_error`` plus the builtin timeout and connection errors), a
full PostgreSQL, or a call that ran longer than ``VECTOR_SLOW_CALL_SECONDS``
once the hold of its event loop by other work that its resume waited behind (after a freeze, the freeze and its
backlog) is taken off (when the loop
has a ``LoopLagMonitor``; a held loop is this process's stall, not the store's).
The governor turns those into smaller index pools, so indexing admits fewer
records while the store is degraded and grows back once it is quiet.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import math
import os
import threading
import time
import weakref
from contextvars import ContextVar
from enum import Enum
from functools import wraps
from typing import TYPE_CHECKING, Any, TypeVar

from app import platform_events
from app.core.db.errors import TooManyConnections
from app.services.llm_gateway.limiter import CrossLoopSemaphore
from app.services.resource_governor.feedback import get_default_downstream_feedback
from app.services.vector_db.models import SearchFailureKind, VectorWriteNotCompleted
from app.services.vector_db.slow_log import log_if_slow
from app.utils.indexing_workers import indexing_worker_count
from app.utils.logging_fields import log_event
from app.utils.loop_lag_monitor import loop_held_seconds

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from app.services.vector_db.interface.vector_db import IVectorDBService

logger = logging.getLogger(__name__)

T = TypeVar("T")


class VectorLane(str, Enum):
    SEARCH = "search"
    INDEXING = "indexing"


#: Vector calls in flight per process for user-facing searches. ``0`` removes the limit.
SEARCH_CONCURRENCY_ENV = "VECTOR_SEARCH_CONCURRENCY"
DEFAULT_SEARCH_CONCURRENCY = 32
#: Vector calls in flight for indexing, summed over the indexing workers (each gets its share, at least 1).
#: ``0`` removes the limit.
INDEXING_CONCURRENCY_ENV = "VECTOR_INDEXING_CONCURRENCY"
DEFAULT_INDEXING_CONCURRENCY = 16
#: A call that took longer than this counts as a timeout for the governor, even when it answered.
SLOW_CALL_ENV = "VECTOR_SLOW_CALL_SECONDS"
DEFAULT_SLOW_CALL_SECONDS = 10.0

# Lifecycle and health probes: a probe must still answer while the lane is full, and its latency is not load.
# ``prepare_points`` builds a write's wire payload before the flush asks for its permit, so it takes none and is no store latency.
_UNGOVERNED_OPS = frozenset({"connect", "disconnect", "close", "health_check", "memory_report", "prepare_points"})
# Calls that build or rebuild an index: their failures still count, their duration says nothing about the store.
_NO_SLOW_SIGNAL_OPS = frozenset({
    "create_collection", "delete_collection", "create_index", "reconcile_storage_layout",
    "reconcile_lexical_scoring", "force_merge", "warmup", "flush_writes", "make_searchable",
    "set_dense_quantization", "set_payload_index_tier",
})
# One upsert call sends every point of a record, in batches of about this many; it is allowed the slow-call time once
# per batch, so a large record that writes at a healthy rate is not read as a slow store.
UPSERT_SLOW_BATCH_POINTS = 500

# Store instances (by id) inside an outer governed call of this task. A provider method that calls another of its own
# methods, directly or from a task it spawned, already holds the outer call's permit: taking a second one could wait
# on itself once the lane is full, and its outcome is reported once, by the outer call.
_in_call: ContextVar[frozenset[int]] = ContextVar("pipeshub_vector_in_call", default=frozenset())

_lanes: weakref.WeakKeyDictionary[object, VectorLane] = weakref.WeakKeyDictionary()


class _Gates:
    lock = threading.Lock()
    gates: dict[VectorLane, CrossLoopSemaphore | None] = {}
    waiting: dict[VectorLane, int] = {}
    slow_seconds: float | None = None


def _env_number(name: str, default: float, *, cast: Callable[[str], float]) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = cast(raw)
    except ValueError:
        logger.warning("vector_traffic.invalid_env", extra={"env": name, "default": default})
        return default
    # NaN passes `< 0` and would silently turn the slow-call signal off; inf is no number of calls or seconds either.
    if not math.isfinite(value) or value < 0:
        logger.warning("vector_traffic.invalid_env", extra={"env": name, "default": default})
        return default
    return value


def lane_limit(lane: VectorLane) -> int | None:
    """Calls one process may have in flight in *lane*; ``None`` is no limit."""
    if lane is VectorLane.SEARCH:
        return int(_env_number(SEARCH_CONCURRENCY_ENV, DEFAULT_SEARCH_CONCURRENCY, cast=int)) or None
    total = int(_env_number(INDEXING_CONCURRENCY_ENV, DEFAULT_INDEXING_CONCURRENCY, cast=int))
    if total == 0:
        return None
    try:
        workers = indexing_worker_count()
    except ValueError:
        workers = 1
    return max(1, total // workers)


def lane_gate(lane: VectorLane) -> CrossLoopSemaphore | None:
    """The process-wide gate of *lane*, built on first use; ``None`` when the lane has no limit."""
    with _Gates.lock:
        if lane not in _Gates.gates:
            limit = lane_limit(lane)
            _Gates.gates[lane] = CrossLoopSemaphore(limit) if limit is not None else None
            if limit is not None:
                platform_events.emit("vector_traffic.lane.limited", lane=lane.value, limit=limit)
            logger.info("vector_traffic.lane", extra={"lane": lane.value, "limit": limit or 0})
        return _Gates.gates[lane]


def slow_call_seconds() -> float:
    with _Gates.lock:
        if _Gates.slow_seconds is None:
            _Gates.slow_seconds = _env_number(SLOW_CALL_ENV, DEFAULT_SLOW_CALL_SECONDS, cast=float) or float("inf")
        return _Gates.slow_seconds


def lane_waiting(lane: VectorLane) -> int:
    """Calls of this process that are waiting for a permit of *lane* right now. Work that can wait (a one-time back-fill) reads it
    to stand aside while the lane is full; ``0`` when the lane has no limit."""
    with _Gates.lock:
        return max(0, _Gates.waiting.get(lane, 0))


def reset_vector_traffic() -> None:
    """Forget the gates and the thresholds read from the environment (test isolation)."""
    with _Gates.lock:
        _Gates.gates.clear()
        _Gates.waiting.clear()
        _Gates.slow_seconds = None


def lane_of(service: object) -> VectorLane | None:
    """The lane *service* was governed for, or ``None``."""
    try:
        return _lanes.get(service)
    except TypeError:
        return None


def transient_failure_kind(service: IVectorDBService, error: BaseException) -> SearchFailureKind | None:
    """Why *error* says the store could not answer, when trying again later may help; ``None`` otherwise."""
    if isinstance(error, TimeoutError):
        return SearchFailureKind.TIMEOUT
    if isinstance(error, ConnectionError):
        return SearchFailureKind.UNAVAILABLE
    if isinstance(error, VectorWriteNotCompleted):
        # The server stopped waiting for the shard: a slow store, which the governor must slow down for. Other statuses say nothing about load.
        return SearchFailureKind.TIMEOUT if error.status == "wait_timeout" else None
    kind = service.transient_search_error(error)
    # A mocked service answers with a mock; only a real verdict counts.
    return kind if isinstance(kind, SearchFailureKind) else None


def report_vector_failure(service: IVectorDBService, error: BaseException) -> None:
    """Tell the governor what a failed call says about the store."""
    feedback = get_default_downstream_feedback()
    name = _service_name(service)
    if isinstance(error, TooManyConnections):
        feedback.report_pool_exhausted(name)
        return
    kind = transient_failure_kind(service, error)
    if kind is SearchFailureKind.TIMEOUT:
        feedback.report_timeout(name)
    elif kind is SearchFailureKind.UNAVAILABLE:
        feedback.report_unavailable(name)


def govern_vector_traffic(store: T, lane: VectorLane | None) -> T:
    """Admit every data call of *store* through *lane* and report its outcome, in place, and return it.

    Wraps per instance like ``announce_store_calls``, so ``type(store)`` stays exact; applied after it, the latency
    histogram keeps measuring the store and not the wait for a permit. ``lane=None`` reports health without a limit.
    """
    for op in dir(type(store)):
        if op.startswith("_") or op in _UNGOVERNED_OPS or not inspect.iscoroutinefunction(
            inspect.getattr_static(type(store), op, None)
        ):
            continue
        setattr(store, op, _governed(getattr(store, op), store, op, lane))
    if lane is not None:
        with contextlib.suppress(TypeError):
            _lanes[store] = lane
    return store


def _governed(
    fn: Callable[..., Coroutine[Any, Any, Any]], store: Any, op: str, lane: VectorLane | None,  # noqa: ANN401
) -> Callable[..., Coroutine[Any, Any, Any]]:
    key = id(store)
    slow_signal = op not in _NO_SLOW_SIGNAL_OPS
    is_upsert = op == "upsert_points"

    @wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        active = _in_call.get()
        if key in active:
            return await fn(*args, **kwargs)
        token = _in_call.set(active | {key})
        try:
            batches = _upsert_batches(args, kwargs) if is_upsert else 1
            allowance = batches if slow_signal else 0
            gate = lane_gate(lane) if lane is not None else None
            if gate is None:
                return await _observed(fn, store, op, allowance, args, kwargs)
            _queued(lane, +1)
            _export_lane(lane, gate)
            queued = True
            try:
                async with gate.slot():
                    _queued(lane, -1)
                    queued = False
                    _export_lane(lane, gate)
                    return await _observed(fn, store, op, allowance, args, kwargs)
            finally:
                if queued:
                    _queued(lane, -1)
                _export_lane(lane, gate)
        finally:
            _in_call.reset(token)

    return wrapper


def _queued(lane: VectorLane, delta: int) -> None:
    # Counted here, not read from the semaphore: a caller joins its queue only after the gauge was last set.
    with _Gates.lock:
        _Gates.waiting[lane] = _Gates.waiting.get(lane, 0) + delta


def _export_lane(lane: VectorLane, gate: CrossLoopSemaphore) -> None:
    platform_events.emit(
        "vector_traffic.lane.measured", lane=lane.value, in_use=gate.in_use, waiting=_Gates.waiting.get(lane, 0)
    )


def _upsert_batches(args: tuple[Any, ...], kwargs: dict[str, Any]) -> int:
    points = kwargs.get("points", args[1] if len(args) > 1 else None)
    try:
        return max(1, -(-len(points) // UPSERT_SLOW_BATCH_POINTS))
    except TypeError:
        return 1


async def _observed(
    fn: Callable[..., Coroutine[Any, Any, Any]],
    store: Any,  # noqa: ANN401
    op: str,
    slow_allowance: int,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:  # noqa: ANN401
    """Run the call and report it. *slow_allowance* is how many slow-call thresholds it may take; ``0`` never counts
    as slow."""
    # Timed from the permit, not from the call: a wait in the lane is this process's own queue, not the store.
    started = time.monotonic()
    try:
        result = await fn(*args, **kwargs)
    except asyncio.CancelledError:
        # A caller's deadline (the search retry's attempt budget, a request deadline) cancels the call it gave up
        # on; that call was slow all the same.
        _report_if_slow(store, op, slow_allowance, started)
        _log_if_slow(fn, store, op, slow_allowance, started, args, kwargs, "cancelled")
        raise
    except Exception as error:
        report_vector_failure(store, error)
        _log_if_slow(fn, store, op, slow_allowance, started, args, kwargs, "failure")
        raise
    _report_if_slow(store, op, slow_allowance, started)
    _log_if_slow(fn, store, op, slow_allowance, started, args, kwargs, "success")
    return result


def _log_if_slow(
    fn: Callable[..., Coroutine[Any, Any, Any]], store: Any, op: str, slow_allowance: int, started: float,  # noqa: ANN401
    args: tuple[Any, ...], kwargs: dict[str, Any], outcome: str,
) -> None:
    """The slow call's own record (``slow_log``), for the calls whose duration says something about the store."""
    if slow_allowance:
        log_if_slow(fn, _service_name(store), op, started, args, kwargs, outcome=outcome, allowance=slow_allowance)


def _report_if_slow(store: Any, op: str, slow_allowance: int, started: float) -> None:  # noqa: ANN401
    if not slow_allowance:
        return
    took = time.monotonic() - started
    threshold = slow_allowance * slow_call_seconds()
    if took < threshold:
        return
    # The loop resumes a call only once the hold in progress when its answer came has ended; the monitor's clock is
    # time.monotonic too.
    held = loop_held_seconds(started)
    if took - held >= threshold:
        get_default_downstream_feedback().report_timeout(_service_name(store))
        return
    log_event(
        logger, "vector_traffic.slow_call_excused", service=_service_name(store), op=op,
        duration_ms=round(took * 1000), loop_held_ms=round(held * 1000), threshold_ms=round(threshold * 1000),
    )


def _service_name(service: object) -> str:
    try:
        name = service.get_service_name()  # type: ignore[attr-defined]
    except Exception:
        return "vector"
    return name if isinstance(name, str) else "vector"
