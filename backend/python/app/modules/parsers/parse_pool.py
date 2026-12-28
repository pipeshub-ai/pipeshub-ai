"""Worker processes for CPU-bound parsing, so a large file cannot stall the event loop.

``asyncio.to_thread`` keeps the loop turning only while the work releases the
GIL. markdown-it, the tree-sitter walk and CSV table detection are Python and
hold it; ``csv.reader`` and ``json.loads`` are C and hold it for the whole
call. A 5 MB source file kept the loop from running for seven seconds, long
enough for the Neo4j, Redis and embedding calls sharing that loop to time out
and read as downstream failures.

The pool is a few *lanes*. A lane is one thread and the one worker process it
talks to, running one job at a time. Because a lane never holds two jobs, a
worker that dies (OOM-killed, segfault) is always the fault of the job it was
running: that job fails and the lane starts a fresh worker for the next one. A
shared ``ProcessPoolExecutor`` would fail every job in flight instead, and its
workers would each re-import the service (see ``parse_worker``).

Only a process that owns a ``ResourceGovernor`` gets a pool (see
``set_resource_governor``). Everywhere else, and for payloads too small to be
worth the hop, callers keep using threads.
"""
from __future__ import annotations

import asyncio
import atexit
import contextvars
import dataclasses
import logging
import os
import pickle
import queue
import select
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from app.capacity.admission import reserve_or_adopt, reserve_or_adopt_blocking
from app.capacity.budget_policy import Demand, Family
from app.capacity.member_budget import AdmissionTimeout, Cancelled
from app.exceptions.indexing_exceptions import IndexingError
from app.modules.parse_engine import pools as class_pools
from app.modules.parse_engine import wiring
from app.modules.parsers import parse_worker, worker_deaths
from app.services.messaging.config import messaging_env
from app.services.parsing.interface import ParseError, ParseErrorCode
from app.services.resource_governor.lanes import parse_lanes_mode
from app.utils.cpu_offload import DEFAULT_OFFLOAD_THRESHOLD_BYTES
from app.utils.env_config import env_int
from app.utils.user_errors import (
    PARSE_WORKER_KILLED_RETRYING,
    PARSE_WORKER_OUT_OF_MEMORY,
    PARSE_WORKER_UNAVAILABLE,
    PROCESSING_TIMED_OUT,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.capacity.member_budget import Permit
    from app.modules.parsers.parse_pool_lanes import LanePool
    from app.services.resource_governor import ResourceGovernor

T = TypeVar("T")

__all__ = [
    "DedicatedPool",
    "ParseWorkerError",
    "parse_pool_workers",
    "pool_stats",
    "run_blocking",
    "set_resource_governor",
    "should_offload",
    "shutdown_parse_pool",
    "submit",
    "submit_dedicated",
]

_logger = logging.getLogger(__name__)

WORKERS_ENV = "PARSE_POOL_WORKERS"
# With the setting unset the pool takes half of the governor's CPU-bound parse
# ceiling, and never more than this.
DEFAULT_MAX_WORKERS = 4
# A worker with nothing to do for this long exits and hands its memory back.
IDLE_SECONDS = 60.0
WORKER_START_SECONDS = 120.0
# How often a waiting lane checks whether its job was abandoned.
_POLL_SECONDS = 0.25
# A worker whose data segment stays this close to its own RLIMIT_DATA (the Excel load's memory
# cap) for this long is stopped from here. At that cap a load can sit inside one C call for
# minutes, where no signal handler runs and the worker's own watcher thread cannot allocate
# either; the worker's watcher stops every other at-cap load within half a second.
_AT_DATA_LIMIT_MARGIN_KB = 4096
_AT_DATA_LIMIT_SECONDS = 3.0
_PYTHON_ROOT = str(Path(__file__).resolve().parents[3])


class ParseWorkerError(ParseError):
    """A parse worker died or overran. The message is the reason people see."""

    def __init__(self, message: str, cause: str, *, retrying: bool = False) -> None:
        super().__init__(ParseErrorCode.PARSE_FAILED, message, {"parse_worker": cause})
        self.cause = cause
        # A worker the kernel killed, on the first death of this record's worker: the record is retried (see
        # ``worker_deaths``), because the file may not be what ran the container out of memory.
        self.retrying_worker_death = retrying


class ParseAbandonedError(IndexingError):
    """The caller stopped waiting, or the pool is shutting down.

    An ``IndexingError`` so that a record caught by a shutdown is retried
    rather than marked as a bad file.
    """


def _current_record_id() -> str | None:
    from app.utils.indexing_timing import current_record_id

    return current_record_id()


class _WorkerUnavailable(Exception):
    """A worker process could not be started at all."""


class _PoolClosed(Exception):
    pass


class _State:
    governor: ResourceGovernor | None = None
    pool: _ParsePool | LanePool | None = None
    # Chat attachments under PARSE_LANES=on: a pool of their own, outside the budget.
    interactive_pool: LanePool | None = None
    # Pools of their own for one kind of interactive job (``submit_dedicated``), by name.
    dedicated: dict[str, _ParsePool] = {}
    lock = threading.Lock()


def set_resource_governor(governor: ResourceGovernor | None) -> None:
    """Turn the pool on for this process, sized from *governor*.

    Called from the lifespan of the services that parse (indexing, parsing,
    and query for chat attachments). A process that never calls it keeps
    parsing in threads, which is what the tests want.
    """
    wiring.assert_compatible()  # PARSE_LANES=on with PARSE_ADMISSION=classes is refused at startup
    _State.governor = governor


def parse_pool_workers() -> int:
    """How many worker processes this process may run. 0 means no pool.

    Never more than the governor's heavy-parse ceiling, which is its count of
    CPU-bound parses the cgroup can carry (after the embedding reservation and
    any ``MAX_CONCURRENT_PARSING`` cap).
    """
    governor = _State.governor
    # Workers are handed their pipes with ``pass_fds``, which is POSIX only.
    if governor is None or os.name != "posix":
        return 0
    cpu_bound_ceiling = max(1, governor.ceilings.heavy)
    if wiring.classes_enabled():
        return wiring.pool_width(cpu_bound_ceiling)
    if parse_lanes_mode() == "on":
        from app.modules.parsers import parse_pool_lanes

        return parse_pool_lanes.pool_width(governor, cpu_bound_ceiling)
    configured = env_int(WORKERS_ENV, -1)
    if configured < 0:
        return max(1, min(DEFAULT_MAX_WORKERS, cpu_bound_ceiling // 2))
    return min(configured, cpu_bound_ceiling)


def should_offload(size: int) -> bool:
    """True when a payload of *size* should be parsed in a worker process."""
    return size >= DEFAULT_OFFLOAD_THRESHOLD_BYTES and parse_pool_workers() > 0


@dataclass
class _Job:
    fn: Callable[..., object]
    args: tuple
    label: str
    size: int
    timeout: float | None = None
    # Never run in the calling thread when no worker can be started: the job is
    # here because it must not allocate in this process.
    require_worker: bool = False
    # What the job is, so lane admission charges the memory it holds (``ParseKind``; None is the
    # fallback charge). ``covered`` is whether a heavy parse permit of this process covers the job.
    kind: object | None = None
    covered: bool = False
    # The record this job parses for, read where the job is made (the record's own task).
    record_id: str | None = field(default_factory=lambda: _current_record_id())
    future: Future = field(default_factory=Future)
    cancelled: threading.Event = field(default_factory=threading.Event)


# The parse workers now running a job: their memory is not free for another (``busy_worker_pids``).
_busy: set[int] = set()


def busy_worker_pids() -> frozenset[int]:
    """The process ids of the parse workers now running a job, in this process's pools."""
    return frozenset(_busy)


class _Worker:
    """One parse worker process and the two pipes to it."""

    def __init__(self, extra_env: dict[str, str] | None = None) -> None:
        request_r, request_w = os.pipe()
        reply_r, reply_w = os.pipe()
        env = dict(os.environ)
        if extra_env:
            env.update(extra_env)
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (_PYTHON_ROOT, env.get("PYTHONPATH")) if p
        )
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-m", parse_worker.__name__, str(request_r), str(reply_w)],
                pass_fds=(request_r, reply_w),
                stdin=subprocess.DEVNULL,
                env=env,
                # Its own process group, so stop() can kill it together with
                # the processes a parse starts (the PDF rasteriser's pool).
                start_new_session=True,
            )
        except OSError as exc:
            for fd in (request_r, request_w, reply_r, reply_w):
                os.close(fd)
            raise _WorkerUnavailable(str(exc)) from exc
        os.close(request_r)
        os.close(reply_w)
        self._requests = os.fdopen(request_w, "wb")
        self._replies = os.fdopen(reply_r, "rb", buffering=0)
        # poll, not select: a busy service holds more than the 1024 descriptors
        # select can address, and these pipes are opened late.
        self._reply_poller = select.poll()
        self._reply_poller.register(self._replies, select.POLLIN)

    def send(self, obj: object) -> None:
        # Blocks until the worker has read it, which it is always doing here: a
        # worker is sent a job only while it waits for one.
        header, payload = parse_worker.encode_frame(obj)  # one that cannot be pickled sends nothing, marks nothing busy
        _busy.add(self.process.pid)
        self._requests.write(header)
        self._requests.write(payload)
        self._requests.flush()

    def reply_ready(self, timeout: float) -> bool:
        """True once a reply (or the end of a dead worker's pipe) can be read."""
        return bool(self._reply_poller.poll(timeout * 1000))

    def receive(self) -> object:
        try:
            return pickle.loads(parse_worker.read_frame(self._replies))
        finally:
            _busy.discard(self.process.pid)

    def alive(self) -> bool:
        return self.process.poll() is None

    def stop(self) -> None:
        # SIGKILL skips the worker's atexit, so a process pool it started would
        # live on orphaned, holding its memory. The group outlives a worker that
        # already died, so this also reaches the children of a crashed one.
        _busy.discard(self.process.pid)
        with suppress(OSError):
            os.killpg(self.process.pid, signal.SIGKILL)
        with suppress(OSError):
            self.process.kill()
        for stream in (self._requests, self._replies):
            with suppress(OSError):
                stream.close()
        with suppress(subprocess.TimeoutExpired):
            self.process.wait(timeout=5)


def _at_data_limit(worker: object) -> bool:
    """True while *worker*'s data segment is within ``_AT_DATA_LIMIT_MARGIN_KB`` of its soft
    RLIMIT_DATA. False with no limit set, and wherever /proc cannot say."""
    pid = getattr(getattr(worker, "process", None), "pid", None)
    if not isinstance(pid, int):
        return False
    try:
        with open(f"/proc/{pid}/limits", encoding="ascii") as limits:
            soft = next((line.split()[3] for line in limits if line.startswith("Max data size")), "unlimited")
        if not soft.isdigit():
            return False
        with open(f"/proc/{pid}/status", encoding="ascii") as status:
            vm_data_kb = next((int(line.split()[1]) for line in status if line.startswith("VmData:")), 0)
    except (OSError, ValueError, IndexError):
        return False
    return vm_data_kb >= int(soft) // 1024 - _AT_DATA_LIMIT_MARGIN_KB


class _Lane:
    """One thread and the worker it owns. Nothing else touches that worker."""

    def __init__(self, pool: _ParsePool) -> None:
        self._pool = pool
        self._worker: _Worker | None = None
        # Held while a job runs and while an idle worker is dropped, so a worker is never stopped under a job and
        # never stopped twice: ``retire_idle`` only takes it without waiting.
        self._lock = threading.Lock()

    def serve(self) -> None:
        jobs = self._pool.jobs
        while True:
            try:
                job = jobs.get(timeout=IDLE_SECONDS)
            except queue.Empty:
                with self._lock:
                    self._drop_worker()
                continue
            if job is None:
                with self._lock:
                    self._drop_worker()
                return
            if not job.future.set_running_or_notify_cancel():
                continue
            with self._lock:
                try:
                    result = self._run(job)
                except BaseException as exc:  # handed to the waiting caller
                    job.future.set_exception(exc)
                else:
                    job.future.set_result(result)

    def retire_idle(self) -> int:
        """Stop this lane's worker if it is idle: 1 if one was stopped. Never waits for a lane that holds a job."""
        if not self._lock.acquire(blocking=False):
            return 0
        try:
            if self._worker is None:
                return 0
            self._drop_worker()
            return 1
        finally:
            self._lock.release()

    def _drop_worker(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.stop()

    def _new_worker(self) -> _Worker:
        return _Worker()

    def _start_worker(self, job: _Job) -> _Worker:
        worker = self._new_worker()
        deadline = time.monotonic() + WORKER_START_SECONDS
        try:
            while not worker.reply_ready(_POLL_SECONDS):
                if self._abandoned(job):
                    raise ParseAbandonedError("parse abandoned before its worker started")
                if time.monotonic() >= deadline:
                    raise _WorkerUnavailable("the worker did not start in time")
            worker.receive()
        except (EOFError, OSError, pickle.UnpicklingError) as exc:
            worker.stop()
            raise _WorkerUnavailable(f"the worker exited while starting: {exc}") from exc
        except BaseException:
            worker.stop()
            raise
        self._worker = worker
        return worker

    def _abandoned(self, job: _Job) -> bool:
        return job.cancelled.is_set() or self._pool.closed.is_set()

    def _send(self, job: _Job) -> _Worker:
        """Hand the job to a live worker. A worker found dead here died idle,
        which is no job's fault, so it is replaced and the job sent again."""
        for attempt in (1, 2):
            worker = self._worker
            if worker is None or not worker.alive():
                self._drop_worker()
                worker = self._start_worker(job)
            try:
                worker.send((job.fn, job.args))
            except OSError:
                self._drop_worker()
                if attempt == 2:
                    raise
            else:
                return worker
        raise AssertionError("unreachable")

    def _run(self, job: _Job) -> object:
        if self._abandoned(job):
            raise ParseAbandonedError("parse abandoned before it started")
        try:
            worker = self._send(job)
        except _WorkerUnavailable as exc:
            if job.require_worker:
                raise ParseWorkerError(PARSE_WORKER_UNAVAILABLE, "unavailable") from exc
            _logger.error(
                "Could not start a parse worker (%s); parsing %s in a thread instead",
                exc, job.label,
            )
            token = _caller_gone.set(lambda: self._abandoned(job))
            try:
                return job.fn(*job.args)
            finally:
                _caller_gone.reset(token)
        except OSError as exc:
            raise self._crashed(job) from exc

        timeout = job.timeout if job.timeout is not None else messaging_env.record_processing_timeout
        deadline = time.monotonic() + timeout
        at_limit_since: float | None = None
        while not worker.reply_ready(_POLL_SECONDS):
            if self._abandoned(job):
                self._drop_worker()
                raise ParseAbandonedError("parse abandoned while it was running")
            now = time.monotonic()
            if not _at_data_limit(worker):
                at_limit_since = None
            elif at_limit_since is None:
                at_limit_since = now
            elif now - at_limit_since >= _AT_DATA_LIMIT_SECONDS:
                self._drop_worker()
                # The pool's own event (its worker was replaced); the record's failure is the raised error's line.
                _logger.info(
                    "Parsing %s (%d bytes) sat at its memory limit for %.0fs; its worker was replaced",
                    job.label, job.size, _AT_DATA_LIMIT_SECONDS,
                )
                raise ParseWorkerError(PARSE_WORKER_OUT_OF_MEMORY, "at_memory_limit")
            if now >= deadline:
                self._drop_worker()
                _logger.info(
                    "Parsing %s (%d bytes) was stopped after %.0fs; its worker was replaced",
                    job.label, job.size, timeout,
                )
                raise ParseWorkerError(PROCESSING_TIMED_OUT, "timed_out")

        try:
            ok, payload, remote_traceback = worker.receive()
        except (EOFError, OSError, pickle.UnpicklingError) as exc:
            raise self._crashed(job) from exc
        if ok:
            return payload
        if isinstance(payload, MemoryError):
            # The heap that ran out stays fragmented in that process; the next job gets a fresh one.
            self._drop_worker()
        payload.add_note(f"Raised in a parse worker:\n{remote_traceback}")
        raise payload

    def _crashed(self, job: _Job) -> ParseWorkerError:
        worker = self._worker
        status = None
        if worker is not None:
            # Read before the worker is stopped: stopping it kills it, which would read as a kill from outside.
            with suppress(subprocess.TimeoutExpired):
                status = worker.process.wait(timeout=1)
        self._drop_worker()  # stops and reaps it
        from app.services.resource_governor.kinds import ParseKind

        # Only an Excel load sets that limit; any other job dying of it (an operator's `ulimit -t`) is the retryable crash below.
        if job.kind is ParseKind.EXCEL_LOAD and worker is not None and worker.process.returncode == -signal.SIGXCPU:
            # The job's own CPU limit ended it (workbook_model._cpu_limited): the same stop as the
            # timeout above, and no sign of memory pressure.
            _logger.warning(
                "Parsing %s (%d bytes) used up its CPU time limit; its worker was replaced",
                job.label, job.size,
            )
            return ParseWorkerError(PROCESSING_TIMED_OUT, "timed_out")
        # The kernel's kill (the OOM killer, a cgroup limit) ends a worker with SIGKILL. The kill lands on the
        # largest-looking worker, which need not be the one whose file used the memory, so the record gets one
        # more try: only a second death of its worker is read as the file being too large. Any other end
        # (a crash, a nonzero exit, an unknown status) is not retried.
        killed = status == -signal.SIGKILL
        retrying = killed and worker_deaths.deaths.is_first(job.record_id)
        _logger.warning(
            "The parse worker died while parsing %s (%d bytes), most likely out of memory. %s",
            job.label, job.size,
            "The record is retried once; a fresh worker takes the next file." if retrying
            else "That record fails; a fresh worker takes the next file.",
        )
        governor = _State.governor
        if governor is not None:
            # Proof of memory exhaustion that the periodic sampler may not see
            # for several seconds, same as a dead Docling or rasterizer worker. It halves the heavy parse
            # limit for a cooldown, so the retry runs with fewer large files beside it.
            governor.report_memory_incident("parse worker died (most likely OOM-killed)")
        if retrying:
            return ParseWorkerError(PARSE_WORKER_KILLED_RETRYING, "crashed", retrying=True)
        return ParseWorkerError(PARSE_WORKER_OUT_OF_MEMORY, "crashed")


class _ParsePool:
    def __init__(self, workers: int) -> None:
        self.workers = workers
        self.jobs: queue.Queue[_Job | None] = queue.Queue()
        self.closed = threading.Event()
        self._submit_lock = threading.Lock()
        self._lanes = [self._make_lane() for _ in range(workers)]
        self._threads = [
            threading.Thread(target=lane.serve, name=f"parse-pool-{i}", daemon=True)
            for i, lane in enumerate(self._lanes)
        ]
        for started, thread in enumerate(self._threads):
            try:
                thread.start()
            except BaseException:
                # No one will own this pool: the lanes already serving would wait on its queue for ever.
                self._threads = self._threads[:started]
                self.shutdown()
                raise

    def _make_lane(self) -> _Lane:
        return _Lane(self)

    def retire_idle(self) -> int:
        return sum(lane.retire_idle() for lane in self._lanes)

    def enqueue(self, job: _Job) -> None:
        with self._submit_lock:
            if self.closed.is_set():
                raise _PoolClosed
            self.jobs.put(job)

    async def submit(self, job: _Job) -> object:
        self.enqueue(job)
        try:
            return await asyncio.wrap_future(job.future)
        except asyncio.CancelledError:
            # A job still queued is dropped by the cancel itself; this stops
            # one that is already running, by having its lane kill the worker.
            job.cancelled.set()
            raise

    def shutdown(self) -> None:
        with self._submit_lock:
            self.closed.set()
        for _ in self._threads:
            self.jobs.put(None)
        for thread in self._threads:
            thread.join(timeout=5)


def _pool(*, interactive: bool = False, kind: object | None = None) -> _ParsePool | LanePool | None:
    workers = parse_pool_workers()
    if workers <= 0:
        return None
    governor = _State.governor
    if governor is not None and wiring.classes_enabled():
        from app.modules.parsers import parse_pool_classes

        return parse_pool_classes.get_pool(class_pools.route(kind, class_pools.current_class()), governor)
    if governor is not None and parse_lanes_mode() == "on":
        from app.modules.parsers import parse_pool_lanes

        return parse_pool_lanes.get_pool(governor, interactive=interactive)
    with _State.lock:
        if _State.pool is None:
            _State.pool = _ParsePool(workers)
            _logger.info("Parse pool ready: up to %d worker process(es)", workers)
        return _State.pool


_LANE_WAIT_S = 3600.0  # a wait for the member budget is always bounded


def _lane_demand(kind: object | None = None, size: int = 0) -> Demand:
    """What a lane reserves when its caller passed no permit: one CPU token, unclassified (big work), and the memory
    its worker is charged for this kind of job (an Excel load grows to ``EXCEL_LOAD_MAX_MB``; it is held nowhere else
    in the container's budget). A job of no known kind reserves no memory, as before.

    With ``PARSE_ADMISSION=classes`` an inspection reserves an inspect token, and any other job the class of
    its admission (small when it has none: an unscoped parse is a small one)."""
    from app.services.resource_governor.kinds import ParseKind, lane_charge_bytes

    demand = wiring.lane_demand(kind, class_pools.current_class()) if wiring.classes_enabled() else Demand(Family.PARSE, 1)
    memory = lane_charge_bytes(kind, size) if isinstance(kind, ParseKind) else 0
    # A demand that already carries its own memory (an inspection's designed 0.1 GiB) keeps it: the kind's lane charge
    # is added only where nothing else holds that memory (an Excel load), never over a figure chosen for the demand.
    return dataclasses.replace(demand, mem_bytes=memory) if memory and not demand.mem_bytes else demand


class _EventToken:
    """A ``threading.Event`` seen as the ledger's cancel token."""

    def __init__(self, event: threading.Event) -> None:
        self._event = event

    def cancelled(self) -> bool:
        return self._event.is_set()


def _capacity_timeout(waited: float) -> Exception:
    """The wait for the member budget ran out: the record queued, nothing failed, so it goes back uncounted."""
    from app.services.messaging.consumer_concurrency import ParseAdmissionTimeout

    return ParseAdmissionTimeout("parsing", waited)


def _covered(kind: object | None) -> bool:
    """Whether a heavy parse permit held by the caller covers this job's memory (read at submit time)."""
    if kind is None or parse_lanes_mode() != "on":
        return False
    from app.services.resource_governor.memory_domain import permit_covers_here

    return permit_covers_here()


# Set in the context of a job that runs in a thread of this process; a worker process is stopped instead.
_caller_gone: contextvars.ContextVar[Callable[[], bool] | None] = contextvars.ContextVar("parse_caller_gone", default=None)


def caller_gone() -> bool:
    """Whether the caller of the job running in this thread was cancelled. The thread itself cannot be stopped, so a
    job asks before it starts work outside the process that nobody waits for any more."""
    gone = _caller_gone.get()
    return gone is not None and gone()


async def submit(
    fn: Callable[..., T],
    *args: object,
    label: str = "",
    size: int = 0,
    timeout: float | None = None,
    interactive: bool = False,
    kind: object | None = None,
    permit: Permit | None = None,
    process_only: bool = False,
) -> T:
    """Run ``fn(*args)`` in a worker process and return its result.

    *fn* must be a module-level function, and it, its arguments and its result
    must pickle. Callers check ``should_offload`` first; without a pool this
    runs in a thread, so it is always safe to call.

    Raises ``ParseWorkerError`` when the worker died or ran past *timeout*
    seconds (``RECORD_PROCESSING_TIMEOUT`` when not given). Only this job
    fails. A thread cannot be stopped, so without a pool *timeout* is not
    enforced.

    *interactive* (a chat attachment a person is waiting on) runs on a pool of
    its own under ``PARSE_LANES=on`` so background indexing cannot hold it up;
    it is ignored otherwise.

    *process_only* never falls back to a thread (which *timeout* cannot stop): with no worker process, or a pool that
    closed under the job, it raises ``ParseWorkerError``.
    """
    if process_only and parse_pool_workers() <= 0:
        raise ParseWorkerError("No parse worker process is available", "no_worker")
    # PIPESHUB_CAPACITY_PROFILE=auto only: the lane adopts the caller's permit, or reserves one when it is given none.
    if permit is None and wiring.classes_enabled():
        permit = class_pools.lane_permit(kind)  # the admission's own permit, never reserved twice
    wait_s = timeout or _LANE_WAIT_S
    try:
        held = await reserve_or_adopt(permit, _lane_demand(kind, size), deadline_s=wait_s)
    except AdmissionTimeout as exc:
        raise _capacity_timeout(wait_s) from exc
    release_here = held is not None
    try:
        pool = _pool(interactive=interactive, kind=kind)
        if pool is None and process_only:
            raise ParseWorkerError("No parse worker process is available", "no_worker")
        if pool is not None:
            job = _Job(fn, args, label, size, timeout, require_worker=process_only, kind=kind, covered=_covered(kind))
            if held is not None:
                # The lane decides when the job is over: it finishes it, kills its worker after a cancel, or drops it
                # while still queued. The tokens go back then, not when the awaiting caller goes away.
                job.future.add_done_callback(lambda _f, p=held: p.release())
                release_here = False
            try:
                return await pool.submit(job)
            except _PoolClosed:
                release_here = held is not None  # never enqueued: nothing else will release it
                if process_only:
                    raise ParseWorkerError("The parse worker pool closed", "pool_closed") from None
        # A thread cannot be stopped: if this coroutine is cancelled, the work goes on and keeps its tokens until it
        # ends, so the permit is released when the thread does, not when the caller goes away.
        gone = threading.Event()
        context = contextvars.copy_context()
        context.run(_caller_gone.set, gone.is_set)
        future = asyncio.get_running_loop().run_in_executor(None, context.run, fn, *args)
        if held is not None:
            future.add_done_callback(lambda _f, p=held: p.release())
            release_here = False
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            gone.set()
            raise
    finally:
        if release_here and held is not None:
            held.release()


@dataclass(frozen=True)
class DedicatedPool:
    """A pool of *workers* lanes kept for one kind of job, by *name*.

    For work a person waits on that is slow enough to hold a lane for seconds (a chat deck): on the shared pool,
    which is often one lane wide, it would queue every other upload in the process behind it.
    """

    name: str
    workers: int


def _dedicated_pool(spec: DedicatedPool) -> _ParsePool:
    with _State.lock:
        pool = _State.dedicated.get(spec.name)
        if pool is None:
            pool = _State.dedicated[spec.name] = _ParsePool(max(1, spec.workers))
            _logger.info("Parse pool %s ready: up to %d worker process(es)", spec.name, pool.workers)
        return pool


async def submit_dedicated(
    spec: DedicatedPool,
    fn: Callable[..., T],
    *args: object,
    label: str = "",
    size: int = 0,
    timeout: float | None = None,
    kind: object | None = None,
    admission_timeout: float | None = None,
) -> T:
    """Run ``fn(*args)`` in a worker of the pool *spec* names, never in this process.

    The same lanes as ``submit``, with the same admission charge for *kind*, but in a pool of its own whatever
    ``PARSE_LANES`` and ``PARSE_ADMISSION`` say: no other caller's job queues ahead of it, and it queues ahead of no
    one else's. Cancelling the awaiting coroutine kills the job's worker. Raises ``ParseWorkerError`` when this
    process has no workers (no governor, not POSIX), and as ``submit`` does when the worker dies or overruns.
    *admission_timeout* bounds the wait for capacity on its own (``ParseAdmissionTimeout`` past it), so a caller with
    a deadline can tell a job that never started from one that ran too long; it defaults to *timeout*.
    """
    if parse_pool_workers() <= 0:
        raise ParseWorkerError(PARSE_WORKER_UNAVAILABLE, "no_worker")
    permit = class_pools.lane_permit(kind) if wiring.classes_enabled() else None
    wait_s = admission_timeout if admission_timeout is not None else timeout or _LANE_WAIT_S
    try:
        held = await reserve_or_adopt(permit, _lane_demand(kind, size), deadline_s=wait_s)
    except AdmissionTimeout as exc:
        raise _capacity_timeout(wait_s) from exc
    try:
        pool = _dedicated_pool(spec)
    except BaseException:
        # The job never reached a queue, so its future will never finish to release the permit.
        if held is not None:
            held.release()
        raise
    job = _Job(fn, args, label, size, timeout, require_worker=True, kind=kind)
    if held is not None:
        job.future.add_done_callback(lambda _f, p=held: p.release())
    try:
        return await pool.submit(job)
    except _PoolClosed:
        if held is not None:
            held.release()
        raise ParseWorkerError(PARSE_WORKER_UNAVAILABLE, "pool_closed") from None


class _OneShotPool:
    """Stands in for a pool so a lane can run a single job on a worker of its own."""

    def __init__(self) -> None:
        self.closed = threading.Event()


_ONE_SHOT_SLOTS = threading.BoundedSemaphore(max(1, env_int("PARSE_ONE_SHOT_WORKERS", 2)))


def run_blocking(
    fn: Callable[..., T],
    *args: object,
    label: str = "",
    size: int = 0,
    timeout: float | None = None,
    cancelled: threading.Event | None = None,
    kind: object | None = None,
    permit: Permit | None = None,
) -> T:
    """Run ``fn(*args)`` in a worker process, blocking the calling thread (never the event loop's).

    Setting *cancelled* makes the job stop: one still waiting for a lane never starts, and
    a running one has its worker killed, so a caller that went away does not leave a lane held.

    For work that must not allocate in this process: it uses a pool lane when
    this process owns a pool, and otherwise a worker started for this one job
    and killed with its process group afterwards (at most
    ``PARSE_ONE_SHOT_WORKERS`` at once). It never falls back to running in the
    calling thread when POSIX workers exist; if none can start it raises
    ``ParseWorkerError``. Without POSIX (no ``pass_fds``) there are no workers
    and *fn* runs in the calling thread.
    """
    if os.name != "posix":
        return fn(*args)
    if permit is None and wiring.classes_enabled():
        permit = class_pools.lane_permit(kind)
    wait_s = timeout or _LANE_WAIT_S
    try:
        held = reserve_or_adopt_blocking(
            permit, _lane_demand(kind, size), deadline_s=wait_s, cancel=_EventToken(cancelled) if cancelled is not None else None
        )
    except AdmissionTimeout as exc:
        raise _capacity_timeout(wait_s) from exc
    except Cancelled as exc:
        raise ParseAbandonedError("parse abandoned while it waited for capacity") from exc
    try:
        return _run_blocking(fn, args, label, size, timeout, cancelled, kind)
    finally:
        if held is not None:
            held.release()


def _run_blocking(
    fn: Callable[..., T],
    args: tuple[object, ...],
    label: str,
    size: int,
    timeout: float | None,
    cancelled: threading.Event | None,
    kind: object | None,
) -> T:
    job = _Job(fn, args, label, size, timeout, require_worker=True, kind=kind, covered=_covered(kind))
    if cancelled is not None:
        job.cancelled = cancelled
    pool = _pool(kind=kind)
    if pool is not None:
        try:
            pool.enqueue(job)
        except _PoolClosed:
            pass
        else:
            return job.future.result()
    with _ONE_SHOT_SLOTS:
        lane = _Lane(_OneShotPool())  # type: ignore[arg-type]
        job.future.set_running_or_notify_cancel()
        try:
            return lane._run(job)
        finally:
            lane._drop_worker()


def retire_idle_parse_workers() -> int:
    """Stop every idle worker of the default pools (the 60 s timer's own stop, now); workers running a job are left alone.
    The class and lane pools keep their own accounting and are not touched: 0 for them."""
    with _State.lock:
        pools = [_State.pool, _State.interactive_pool, *_State.dedicated.values()]
    return sum(pool.retire_idle() for pool in pools if isinstance(pool, _ParsePool))


def shutdown_parse_pool() -> bool:
    """Stop the workers, killing any job still running. True if a pool existed."""
    closed_classes = False
    if wiring.classes_enabled():
        from app.modules.parsers import parse_pool_classes

        closed_classes = parse_pool_classes.shutdown()
    with _State.lock:
        pool, _State.pool = _State.pool, None
        interactive, _State.interactive_pool = _State.interactive_pool, None
        dedicated, _State.dedicated = list(_State.dedicated.values()), {}
    for each in dedicated:
        each.shutdown()
    if interactive is not None:
        interactive.shutdown()
    if pool is None:
        return interactive is not None or closed_classes or bool(dedicated)
    pool.shutdown()
    return True


def pool_stats() -> dict[str, object]:
    """The pool gauges of ``/health`` under ``PARSE_LANES=on``; empty otherwise."""
    if wiring.classes_enabled():
        from app.modules.parsers import parse_pool_classes

        return parse_pool_classes.stats()
    if parse_lanes_mode() != "on":
        return {}
    from app.modules.parsers import parse_pool_lanes

    return parse_pool_lanes.pool_stats()


atexit.register(shutdown_parse_pool)
