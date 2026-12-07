"""Where a graph call's time goes: per statement and per indexed record.

Every graph provider funnels its statements through one narrow place (the Neo4j client's ``execute_query``, the ArangoDB
client's query methods, the PostgreSQL unit of work's ``_run``). Each of them wraps the call in :func:`graph_call` (or the
:func:`measured` decorator); callers of the providers are unchanged.

A call yields one :class:`GraphCallSample`:

* ``wall_ms``: the whole call, retries and session open/close included.
* ``server_ms``: work the database reports for itself. Neo4j: ``result_available_after + result_consumed_after`` of the result
  summary. ArangoDB: the cursor's ``extra.stats.executionTime``. ``None`` where the driver does not say (PostgreSQL).
* ``pool_ms``: time before the server started on the statement. The async Neo4j driver does not expose its pool, so this is the
  time ``run`` took minus the server's ``result_available_after``: connection acquisition plus one network round trip.
  ``None`` where it cannot be told apart.
* ``loop_late_ms``: how long the event loop took to run a zero-delay callback scheduled when the call started, that is how
  far behind the loop was while this call began. It is a probe, not the lateness of the resume itself. The calls that start in
  the same pass of the loop share one callback; each is timed from its own start.
* ``client_ms``: ``wall - server - pool``, floored at 0: result decoding, retries, session handling, waiting on the loop.
* ``rows``, ``error`` (the exception's class name, never its text), ``writes`` and the server's update ``counters`` when the
  driver reports them (a hook can compare them with what a statement was meant to change).

Samples never carry a statement's text or parameters, nor any record content (contract: ``docs/logging.md``).

Aggregation is in memory: a fixed-bucket histogram per ``(backend, statement)`` (:func:`snapshot`, served by the indexing
service's ``/health``), and an optional JSON-lines file per process (``GRAPH_CALL_METRICS_SINK``, the pid added before the extension) that is size bounded
and rotated once.

Attribution: the indexing timeline binds a :class:`RecordGraphCounters` (:func:`bind_counters`) for the length of a record's
job; calls made in that context, or in tasks it spawned, add to it, and the totals go on that record's ``index.end``. A call
made outside any record is counted in the ``background`` bucket.

``GRAPH_CALL_METRICS=off`` turns all of it off: no sample, no probe, no state touched.
"""

from __future__ import annotations

import asyncio
import atexit
import bisect
import contextlib
import contextvars
import functools
import json
import logging
import math
import os
import queue
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

from app.utils import db_query_log

if TYPE_CHECKING:
    from types import CodeType, TracebackType

__all__ = [
    "COUNTER_NAMES",
    "GraphCall",
    "GraphCallSample",
    "RecordGraphCounters",
    "add_listener",
    "bind_counters",
    "current_call",
    "graph_call",
    "measured",
    "metrics_enabled",
    "remove_listener",
    "reset",
    "snapshot",
    "unbind_counters",
]

_T = TypeVar("_T")
_logger = logging.getLogger("graph_call_metrics")

_OFF = frozenset({"off", "0", "false", "no"})
_SINK_PATH_ENV = "GRAPH_CALL_METRICS_SINK"
_SINK_MAX_MB_ENV = "GRAPH_CALL_METRICS_SINK_MAX_MB"
_DEFAULT_SINK_MAX_MB = 64.0
_SINK_FLUSH_EVERY = 64
_SINK_QUEUE_MAX = 10_000

#: Frames that only forward a call: the statement is named after whoever called them.
_PASSTHROUGH = frozenset({"execute_query", "_execute_hinted", "execute_aql", "_kh_query"})

# Bucket upper edges (ms): 0.05 ms growing by 1.25x, up to about six minutes. A percentile is the upper edge of the bucket
# it falls in, so it is at most 25 % above the true value.
_EDGES: tuple[float, ...] = tuple(0.05 * 1.25**k for k in range(72))

#: The server's update counters kept on a sample (only those that are not zero).
COUNTER_NAMES = (
    "nodes_created", "nodes_deleted", "relationships_created", "relationships_deleted", "properties_set",
    "labels_added", "labels_removed",
)
_MAX_LIST_SCAN = 64


def metrics_enabled() -> bool:
    """``GRAPH_CALL_METRICS`` is not ``off`` (also ``0``, ``false``, ``no``). Read per call, so a test can switch it."""
    return os.environ.get("GRAPH_CALL_METRICS", "").strip().lower() not in _OFF


class GraphCallSample(NamedTuple):
    """One finished graph call: statement name and numbers, nothing the statement carried.

    A tuple, so it is immutable and cheap to build: one is made per graph call."""

    backend: str
    statement: str
    wall_ms: float
    server_ms: float | None
    pool_ms: float | None
    loop_late_ms: float
    client_ms: float
    rows: int | None
    error: str | None
    writes: bool | None
    counters: Mapping[str, int] | None
    scope: str  # "record" or "background"


class RecordGraphCounters:
    """Graph totals of one record's job. Tasks the job spawns share it, as they share its timeline.

    Updated from the loop's thread; a count lost to a race between threads costs a metric, never a result.
    """

    __slots__ = ("record_id", "calls", "wall_ms", "server_ms", "pool_ms", "loop_late_ms", "client_ms", "record_reads", "errors")

    def __init__(self, record_id: str | None = None) -> None:
        self.record_id = record_id
        self.calls = 0
        self.wall_ms = 0.0
        self.server_ms = 0.0
        self.pool_ms = 0.0
        self.loop_late_ms = 0.0
        self.client_ms = 0.0
        self.record_reads = 0
        self.errors = 0

    def add(self, sample: GraphCallSample, *, record_read: bool = False) -> None:
        self.calls += 1
        self.wall_ms += sample.wall_ms
        self.server_ms += sample.server_ms or 0.0
        self.pool_ms += sample.pool_ms or 0.0
        self.loop_late_ms += sample.loop_late_ms
        self.client_ms += sample.client_ms
        if record_read:
            self.record_reads += 1
        if sample.error is not None:
            self.errors += 1

    def as_fields(self) -> dict[str, object]:
        """The ``index.end`` fields, in milliseconds to 0.01 ms; empty when the record made no graph call."""
        if not self.calls:
            return {}
        return {
            "graph_calls": self.calls,
            "graph_ms": round(self.wall_ms, 2),
            "graph_server_ms": round(self.server_ms, 2),
            "graph_pool_ms": round(self.pool_ms, 2),
            "graph_loop_late_ms": round(self.loop_late_ms, 2),
            "graph_client_ms": round(self.client_ms, 2),
            "record_reads": self.record_reads,
        }

    def as_dict(self) -> dict[str, object]:
        return {
            "calls": self.calls, "wall_ms": round(self.wall_ms, 2), "server_ms": round(self.server_ms, 2),
            "pool_ms": round(self.pool_ms, 2), "loop_late_ms": round(self.loop_late_ms, 2),
            "client_ms": round(self.client_ms, 2), "errors": self.errors,
        }


_COUNTERS: contextvars.ContextVar[RecordGraphCounters | None] = contextvars.ContextVar("graph_record_counters", default=None)
_CALL: contextvars.ContextVar[GraphCall | None] = contextvars.ContextVar("graph_current_call", default=None)


def bind_counters(counters: RecordGraphCounters) -> contextvars.Token:
    """Attribute the graph calls of this task (and the tasks it spawns) to ``counters``."""
    return _COUNTERS.set(counters)


def unbind_counters(token: contextvars.Token) -> None:
    with contextlib.suppress(ValueError):  # another context than the one that set it: that context is gone, so is the value
        _COUNTERS.reset(token)


def current_call() -> GraphCall | None:
    """The call this task is making, for code deep inside a client to report what only it can see; None when off."""
    return _CALL.get()


class _Stat:
    """Aggregate of one statement."""

    __slots__ = (
        "count", "errors", "wall_ms", "server_ms", "server_count", "pool_ms", "pool_count", "loop_late_ms", "client_ms", "rows",
        "buckets",
    )

    def __init__(self) -> None:
        self.count = 0
        self.errors = 0
        self.wall_ms = 0.0
        self.server_ms = 0.0
        self.server_count = 0
        self.pool_ms = 0.0
        self.pool_count = 0
        self.loop_late_ms = 0.0
        self.client_ms = 0.0
        self.rows = 0
        self.buckets = [0] * (len(_EDGES) + 1)

    def add(self, sample: GraphCallSample) -> None:
        self.count += 1
        self.wall_ms += sample.wall_ms
        self.loop_late_ms += sample.loop_late_ms
        self.client_ms += sample.client_ms
        self.rows += sample.rows or 0
        if sample.error is not None:
            self.errors += 1
        if sample.server_ms is not None:
            self.server_ms += sample.server_ms
            self.server_count += 1
        if sample.pool_ms is not None:
            self.pool_ms += sample.pool_ms
            self.pool_count += 1
        self.buckets[bisect.bisect_left(_EDGES, sample.wall_ms)] += 1

    def percentile(self, q: float) -> float:
        target = q * self.count
        seen = 0
        for index, n in enumerate(self.buckets):
            seen += n
            if n and seen >= target:
                return _EDGES[min(index, len(_EDGES) - 1)]
        return 0.0

    def as_dict(self) -> dict[str, object]:
        return {
            "count": self.count, "errors": self.errors, "rows": self.rows,
            "sum_ms": round(self.wall_ms, 2),
            "p50_ms": round(self.percentile(0.50), 2), "p95_ms": round(self.percentile(0.95), 2),
            "p99_ms": round(self.percentile(0.99), 2),
            "server_ms": round(self.server_ms, 2) if self.server_count else None,
            "pool_ms": round(self.pool_ms, 2) if self.pool_count else None,
            "loop_late_ms": round(self.loop_late_ms, 2), "client_ms": round(self.client_ms, 2),
        }


class _Sink:
    """JSON lines, appended; at ``max_bytes`` the file moves to ``<path>.1`` (replacing the last one) and a new one starts."""

    def __init__(self, path: str, max_bytes: int) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self._file: Any = None
        self._size = 0
        self._pending = 0

    def write(self, line: str) -> None:
        if self._file is None:
            self._file = open(self.path, "a", encoding="utf-8")
            self._size = self._file.tell()
        self._file.write(line)
        self._size += len(line)
        self._pending += 1
        if self._size >= self.max_bytes:
            self.close()
            os.replace(self.path, self.path + ".1")
        elif self._pending >= _SINK_FLUSH_EVERY:
            self._file.flush()
            self._pending = 0

    def close(self) -> None:
        file, self._file, self._pending = self._file, None, 0
        if file is not None:
            file.close()


def _sink_path(base: str) -> str:
    """The file this process writes: ``<name>.<pid><ext>``. Processes that share the setting never share a file, so each file's
    size bound and its one rotation are the writer's own."""
    stem, ext = os.path.splitext(base)
    return f"{stem}.{os.getpid()}{ext}"


def _sink_max_bytes() -> int:
    """``GRAPH_CALL_METRICS_SINK_MAX_MB`` as bytes (at least 1 KiB); anything that is not a finite positive number is the default."""
    try:
        megabytes = float(os.environ.get(_SINK_MAX_MB_ENV, _DEFAULT_SINK_MAX_MB))
    except ValueError:
        megabytes = _DEFAULT_SINK_MAX_MB
    if not math.isfinite(megabytes) or megabytes <= 0:
        megabytes = _DEFAULT_SINK_MAX_MB
    try:
        return max(int(megabytes * 1024 * 1024), 1024)
    except OverflowError:
        return int(_DEFAULT_SINK_MAX_MB * 1024 * 1024)


class _Registry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # The sink's file I/O has a lock of its own: `snapshot()` (the health endpoint, on the event loop) takes `_lock` and must never
        # wait for a disk write another thread is making.
        self._sink_lock = threading.Lock()
        # The file is written by a thread of its own (`_drain`): a graph call is made on the event loop, which must not wait for a
        # disk. Best effort, bounded: a sample that finds the queue full is not written.
        self._sink_start_lock = threading.Lock()      # starts the writer; never held across file I/O, so a call is never made to wait for a disk
        self._sink_queue: queue.Queue[GraphCallSample] = queue.Queue(maxsize=_SINK_QUEUE_MAX)
        self._sink_thread: threading.Thread | None = None
        self._stats: dict[tuple[str, str], _Stat] = {}
        self._background = RecordGraphCounters()
        self._listeners: list[Callable[[GraphCallSample], None]] = []
        self._sink: _Sink | None = None
        self._sink_key: tuple[str, int] | None = None

    def record(self, sample: GraphCallSample) -> None:
        key = (sample.backend, sample.statement)
        with self._lock:
            stat = self._stats.get(key)
            if stat is None:
                stat = self._stats[key] = _Stat()
            stat.add(sample)
            if sample.scope == "background":
                self._background.add(sample)
        if os.environ.get(_SINK_PATH_ENV, "").strip():
            self._queue_for_sink(sample)
        for listener in tuple(self._listeners):
            try:
                listener(sample)
            except Exception:  # a hook never breaks the query; one that must fail a test records and asserts later
                _logger.warning("graph call listener %r raised", listener, exc_info=True)

    def _queue_for_sink(self, sample: GraphCallSample) -> None:
        with self._sink_start_lock:
            if self._sink_thread is None or not self._sink_thread.is_alive():
                self._sink_thread = threading.Thread(target=self._drain, name="graph-call-sink", daemon=True)
                self._sink_thread.start()
        with contextlib.suppress(queue.Full):
            self._sink_queue.put_nowait(sample)

    def _drain(self) -> None:
        while True:
            sample = self._sink_queue.get()
            try:
                with self._sink_lock:
                    self._write_sink(sample)
            except Exception:  # the sink never breaks anything; _write_sink has said what failed
                _logger.debug("graph call sink sample dropped", exc_info=True)
            finally:
                self._sink_queue.task_done()

    def flush(self) -> None:
        """Wait until every queued sample has been written (a test reads the file; a process ends)."""
        if self._sink_thread is not None and self._sink_thread.is_alive():
            self._sink_queue.join()

    def _write_sink(self, sample: GraphCallSample) -> None:
        base = os.environ.get(_SINK_PATH_ENV, "").strip()
        if not base:
            return
        path = _sink_path(base)
        max_bytes = _sink_max_bytes()
        try:
            if self._sink is None or self._sink_key != (path, max_bytes):
                if self._sink is not None:
                    self._sink.close()
                self._sink, self._sink_key = _Sink(path, max_bytes), (path, max_bytes)
            self._sink.write(json.dumps({
                "ts": round(time.time(), 3), "backend": sample.backend, "statement": sample.statement,
                "wall_ms": round(sample.wall_ms, 3),
                "server_ms": None if sample.server_ms is None else round(sample.server_ms, 3),
                "pool_ms": None if sample.pool_ms is None else round(sample.pool_ms, 3),
                "loop_late_ms": round(sample.loop_late_ms, 3), "client_ms": round(sample.client_ms, 3),
                "rows": sample.rows, "error": sample.error, "scope": sample.scope,
            }, separators=(",", ":")) + "\n")
        except Exception:
            _logger.warning("graph call sink %s failed; it is off for this process", path, exc_info=True)
            self._sink = None
            os.environ[_SINK_PATH_ENV] = ""

    def snapshot(self, top: int) -> dict[str, object]:
        with self._lock:
            ranked = sorted(self._stats.items(), key=lambda item: item[1].wall_ms, reverse=True)
            return {
                "enabled": metrics_enabled(),
                "pid": os.getpid(),
                "calls": sum(stat.count for stat in self._stats.values()),
                "sum_ms": round(sum(stat.wall_ms for stat in self._stats.values()), 2),
                "background": self._background.as_dict(),
                "statements": [
                    {"backend": backend, "statement": statement, **stat.as_dict()}
                    for (backend, statement), stat in ranked[:top]
                ],
                "statements_total": len(ranked),
            }

    def reset(self) -> None:
        self.flush()
        with self._lock:
            self._stats.clear()
            self._background = RecordGraphCounters()
        with self._sink_lock:
            if self._sink is not None:
                self._sink.close()
            self._sink = self._sink_key = None

    def close_sink(self) -> None:
        self.flush()
        with self._sink_lock:
            if self._sink is not None:
                self._sink.close()


_REGISTRY = _Registry()
atexit.register(_REGISTRY.close_sink)


def snapshot(top: int = 25) -> dict[str, object]:
    """Per-statement aggregates of this process, largest total time first, for ``/health``."""
    return _REGISTRY.snapshot(top)


def flush() -> None:
    """Wait until the sink has written every sample handed to it."""
    _REGISTRY.flush()


def reset() -> None:
    """Forget every aggregate and close the sink (tests)."""
    _REGISTRY.reset()


def add_listener(listener: Callable[[GraphCallSample], None]) -> None:
    """Call ``listener`` with every finished sample (a test-mode check of a statement's update counters, say)."""
    _REGISTRY._listeners.append(listener)


def remove_listener(listener: Callable[[GraphCallSample], None]) -> None:
    if listener in _REGISTRY._listeners:
        _REGISTRY._listeners.remove(listener)


_NAMES: dict[CodeType, str] = {}


def _statement_name(skip: tuple[str, ...], op: str, name: str | None) -> str:
    """``module.Class.method`` of the first caller outside the client, past plain forwarders; ``unattributed.<op>`` when there is none."""
    frame = db_query_log.caller_origin((*skip, __name__))
    while frame is not None and frame.f_code.co_name in _PASSTHROUGH and frame.f_back is not None:
        frame = frame.f_back
    if frame is None:
        base = f"unattributed.{op}"  # a client coroutine run as its own task (gather, create_task): no caller frame survives
    else:
        code = frame.f_code
        base = _NAMES.get(code)
        if base is None:
            base = _NAMES[code] = f"{frame.f_globals.get('__name__', '').rsplit('.', 1)[-1]}.{code.co_qualname}"
    return f"{base}#{name}" if name else base


def _mentions(record_id: str, values: tuple[object, ...]) -> bool:
    """A value of the call (or of a dict, or a short list, in it) is exactly ``record_id``. Nothing of it is kept."""
    for value in values:
        if isinstance(value, str):
            if value == record_id:
                return True
        elif isinstance(value, Mapping):
            if any(isinstance(v, str) and v == record_id for v in value.values()):
                return True
        elif isinstance(value, (list, tuple)) and len(value) <= _MAX_LIST_SCAN and record_id in value:
            return True
    return False


class _NoCall:
    """What :func:`graph_call` returns when metrics are off."""

    __slots__ = ()

    def __enter__(self) -> _NoCall:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def note_server(self, server_ms: float | None, pool_ms: float | None = None) -> None:
        return None

    def note_updates(self, *, writes: bool | None, counters: Mapping[str, int] | None = None) -> None:
        return None

    def set_rows(self, result: object) -> None:
        return None


_NOOP = _NoCall()
# The calls started in this pass of each loop, waiting for its one probe. Only that loop's thread touches its entry.
# shortcut: a loop closed with its probe still queued stays here (one entry per such loop, never in a running service); use a
# WeakKeyDictionary if short-lived loops ever make graph calls.
_PROBES: dict[asyncio.AbstractEventLoop, list[GraphCall]] = {}


def _probe(loop: asyncio.AbstractEventLoop, calls: list[GraphCall]) -> None:
    now = loop.time()
    try:
        for call in calls:
            call._late_ms = (now - call._joined) * 1000.0  # from the call's own start, not the first call of the pass
    finally:
        if _PROBES.get(loop) is calls:
            del _PROBES[loop]


def not_measured() -> _NoCall:
    """The stand-in for a statement that is not a graph call (it is used like :func:`graph_call`'s result)."""
    return _NOOP


class GraphCall:
    """One call being measured. Use as ``with graph_call(...) as call:`` around the awaited statement."""

    __slots__ = (
        "backend", "statement", "started", "rows", "server_ms", "pool_ms", "writes", "counters", "_values", "_late_ms",
        "_token", "_record", "_joined",
    )

    def __init__(self, backend: str, statement: str, values: tuple[object, ...]) -> None:
        self.backend = backend
        self.statement = statement
        self._values = values
        self.rows: int | None = None
        self.server_ms: float | None = None
        self.pool_ms: float | None = None
        self.writes: bool | None = None
        self.counters: Mapping[str, int] | None = None
        self._late_ms = 0.0
        self._record = _COUNTERS.get()
        self._token = _CALL.set(self)
        loop = asyncio._get_running_loop()  # None, not an error, outside a loop
        if loop is not None:
            self._joined = loop.time()
            batch = _PROBES.get(loop)
            if batch is None:
                batch = _PROBES[loop] = []
                # A Context of its own: one Context cannot be entered by two probes at once (loops on other threads). An empty one
                # costs less than a copy of the caller's, which the probe does not read.
                loop.call_soon(_probe, loop, batch, context=contextvars.Context())
            batch.append(self)
        self.started = time.perf_counter()

    def note_server(self, server_ms: float | None, pool_ms: float | None = None) -> None:
        """What the driver reported; a retried call adds its attempts up."""
        if server_ms is not None:
            self.server_ms = (self.server_ms or 0.0) + server_ms
        if pool_ms is not None:
            self.pool_ms = (self.pool_ms or 0.0) + pool_ms

    def note_updates(self, *, writes: bool | None, counters: Mapping[str, int] | None = None) -> None:
        self.writes = writes
        self.counters = counters

    def set_rows(self, result: object) -> None:
        if isinstance(result, (list, tuple)):
            self.rows = len(result)

    def __enter__(self) -> GraphCall:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        wall_ms = (time.perf_counter() - self.started) * 1000.0
        try:  # noqa: SIM105 (contextlib.suppress adds three calls to every graph call)
            _CALL.reset(self._token)
        except ValueError:  # exited in another context than it entered; nothing of this call is bound there
            pass
        try:
            self._finish(wall_ms, exc_type)
        except Exception:  # measuring never breaks the query
            _logger.debug("graph call sample dropped", exc_info=True)
        self._values = ()

    def _finish(self, wall_ms: float, exc_type: type[BaseException] | None) -> None:
        server, pool, record = self.server_ms, self.pool_ms, self._record
        sample = GraphCallSample(
            backend=self.backend, statement=self.statement, wall_ms=wall_ms, server_ms=server, pool_ms=pool,
            loop_late_ms=self._late_ms, client_ms=max(0.0, wall_ms - (server or 0.0) - (pool or 0.0)), rows=self.rows,
            error=None if exc_type is None else exc_type.__name__, writes=self.writes, counters=self.counters,
            scope="background" if record is None else "record",
        )
        if record is not None:
            rid = record.record_id
            record.add(sample, record_read=bool(rid) and self.writes is not True and _mentions(rid, self._values))
        _REGISTRY.record(sample)


def graph_call(
    backend: str, op: str, *, skip: tuple[str, ...] = (), name: str | None = None, values: tuple[object, ...] = (),
    writes: bool | None = None,
) -> GraphCall | _NoCall:
    """Measure the statement run inside the ``with``.

    ``skip``: module names of the client between the caller and here (as for :func:`db_query_log.query_ended`).
    ``name``: a more specific name for one of several statements a method runs. ``values``: the call's arguments, looked at (not
    kept) to tell whether it mentions the bound record's id. ``writes``: what the client knows before the call is made (a statement that
    changes data is not a read of the record, whichever backend runs it); a client that learns it from the reply sets it with
    :meth:`GraphCall.note_updates` instead.
    """
    if not metrics_enabled():
        return _NOOP
    call = GraphCall(backend, _statement_name(skip, op, name), values)
    call.writes = writes
    return call


def measured(
    backend: str, op: str, *, skip: tuple[str, ...] = (), writes: bool | None = None,
) -> Callable[[Callable[..., Awaitable[_T]]], Callable[..., Awaitable[_T]]]:
    """Decorate an async client method: its calls are measured, its result and exceptions pass through unchanged."""
    def wrap(method: Callable[..., Awaitable[_T]]) -> Callable[..., Awaitable[_T]]:
        @functools.wraps(method)
        async def run(self: Any, *args: object, **kwargs: object) -> _T:  # noqa: ANN401
            with graph_call(backend, op, skip=skip, values=(*args, *kwargs.values()), writes=writes) as call:
                result = await method(self, *args, **kwargs)
                call.set_rows(result)
                return result
        return run
    return wrap
