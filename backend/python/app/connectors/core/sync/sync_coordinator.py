"""The one thing that decides whether a sync may run, and holds it while it does.

Admission used to be spread across five places — the dispatcher's `is_running`,
the lease, a capacity check, `start_if_idle`, and the consumer's capacity gate —
of which only the lease was authoritative. The other four were approximations,
and the gaps between them produced real defects: a status written after the lease
was released, and an `ignore_local_task` flag whose only purpose was to stop a
finalizer declining the request it was handing back.

So there is one question, `begin()`, answered in one place. Capacity is decided
inside it, in the same critical section that grants the lease, which is what
removes the acquire-check-release window entirely.

The task handle lives on the lease. An `asyncio.Task` cannot cross a process
boundary, so something local must hold it — but it is a *cancellation handle*,
never an input to the admission decision. Tying its lifetime to the lease's is
what keeps that distinction from eroding again.

`LocalSyncCoordinator` is the implementation here: one sync worker, so nothing
outside this process needs excluding and the in-process registry is already
exact. It is installed through `app.edition_services.create_coordinator`, so a
build with a different admission rule supplies its own without touching this
module. Nothing here imports redis.
"""

import asyncio
import logging
import math
import os
import socket
import time
from collections.abc import Coroutine, Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from app.config.constants.arangodb import AppStatus
from app.connectors.core.sync.task_manager import SyncTaskManager

_LEASE_PREFIX = "pipeshub:sync:lease:"
_STOP_PREFIX = "pipeshub:sync:stop:"


def executor_identity() -> str:
    """A consumer name that is stable across restarts.

    The Redis Streams pending-entries list is keyed by consumer name, so a
    PID-based id orphans this consumer's in-flight entries on every restart and
    `XAUTOCLAIM` will not reclaim them: it skips same-name entries.
    """
    # The index is appended even to an explicit id. Setting
    # CONNECTOR_SYNC_EXECUTOR_ID used to short-circuit before it, which gave
    # every process in one container the same name, and a shared name means
    # XAUTOCLAIM can never reclaim their pending work.
    index = os.getenv("CONNECTOR_SYNC_EXECUTOR_INDEX", "0")
    explicit = os.getenv("CONNECTOR_SYNC_EXECUTOR_ID")
    if explicit:
        return f"{explicit}-{index}"
    host = os.getenv("HOSTNAME") or socket.gethostname()
    return f"{host}-sync-exec-{index}"


def process_identity() -> str:
    """Unique per process, for anything that claims ownership.

    `executor_identity` is deliberately *stable*, which makes it identical for
    every process in one container: they share a HOSTNAME and index. An
    ownership check against it would therefore have each of them conclude it
    owns the thing. Ownership has to distinguish processes, so this appends the
    pid; the stable name stays available for the Redis Streams consumer, whose
    pending-entries list must survive a restart.
    """
    return f"{executor_identity()}-p{os.getpid()}"


def leader_owner_identity() -> str:
    """The owner name for a leader lease: stable across a restart of this process, so a lease that a
    killed process left behind is taken back at once instead of after its TTL. With several workers in
    one container the stable name would be shared, so each worker gets its own (and waits out the TTL).
    The host name leads even when CONNECTOR_SYNC_EXECUTOR_ID is set, so hosts that share that id never
    share a lease."""
    # Deferred: edition_services imports this module.
    from app.edition_services import max_connector_workers

    identity = process_identity() if max_connector_workers() > 1 else executor_identity()
    return f"{os.getenv('HOSTNAME') or socket.gethostname()}:{identity}"


# What an unreadable replica count stands for: more than one, so nothing destructive assumes it is alone.
_UNREADABLE_REPLICAS = 2


def _replica_count(name: str) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return 1
    if not (raw.isascii() and raw.isdigit()):
        return _UNREADABLE_REPLICAS
    return max(int(raw), 1)


def app_max_replicas() -> int:
    """How many app replicas may run at once, set by the Helm chart: ``PIPESHUB_APP_MAX_REPLICAS`` (the most the release
    runs) or ``PIPESHUB_APP_MAX_PODS`` (that plus a rollout's surge pods), whichever is larger. The surge counts: a pod that
    starts while the old one still syncs must not take that sync for one a crash left behind. Unset is one (Compose, the
    desktop app); a value that is not a whole number counts as more than one."""
    return max(_replica_count("PIPESHUB_APP_MAX_REPLICAS"), _replica_count("PIPESHUB_APP_MAX_PODS"))


# On a running row: the pod (host name) whose connectors process started the run it shows. Written with the run's start.
SYNC_RUN_POD = "syncRunPod"


def this_pod() -> str:
    return os.getenv("HOSTNAME") or socket.gethostname()


def run_left_by_this_pod(doc: dict, *, workers: int, sync_executor: bool) -> bool:
    """The run a running row shows was started in this pod, by a connectors process that is gone: this pod runs one such process
    (``workers``), and the caller has already found that this one is not running it (it was restarted after a crash). A one-pod
    release counts a rollout's surge pod, so without this a restarted container would leave its own dead run for the stale window.
    A row that shows no run (queued, idle, only locked) still names the pod of its last one, which ended: it is not taken. Nor is
    a row with no pod (started by a process on an earlier version). Not with the sync executor: its runs are not
    this pod's."""
    if doc.get("status") not in (AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value):
        return False
    pod = doc.get(SYNC_RUN_POD)
    return bool(pod) and pod == this_pod() and workers == 1 and not sync_executor


# On a release of one pod the only other pod is a rollout's surge pod or the one it replaced, and a live run there moves its
# heartbeat every minute. A run that pod recorded whose heartbeat stood this long was left by a pod that is gone.
REPLACED_POD_STALE_AFTER_SEC = 300


def run_left_by_replaced_pod(doc: dict, *, workers: int, sync_executor: bool) -> bool:
    """The run a running row shows was started by another pod of a one-pod release (``PIPESHUB_APP_MAX_REPLICAS`` is 1), with
    one connectors process per pod and no sync executor: once its heartbeat has stood for ``REPLACED_POD_STALE_AFTER_SEC``,
    that pod is gone and no other process can be running it. A replacement pod has a new name, so without this its run waits
    for the whole stale window. A row with no pod (started by a process on an earlier version) is not taken."""
    if doc.get("status") not in (AppStatus.SYNCING.value, AppStatus.FULL_SYNCING.value):
        return False
    pod = doc.get(SYNC_RUN_POD)
    return (
        bool(pod) and pod != this_pod() and workers == 1 and not sync_executor
        and _replica_count("PIPESHUB_APP_MAX_REPLICAS") == 1
    )


def connector_processes(workers: int) -> int:
    """How many connectors processes may run at once: ``workers`` in each replica. More than one means a sync can be
    running in another process, where this one cannot see it."""
    return workers * app_max_replicas()


def max_concurrent_syncs() -> int:
    """How many syncs one process may run at once.

    Per process, so the deployment-wide ceiling is workers x this. Parsed on
    every call rather than at import so a test can move it, but a malformed
    value must not silently remove the limit — see `_safe_limit`.
    """
    return max(1, int(os.getenv("CONNECTOR_SYNC_MAX_CONCURRENT", "8")))


def _safe_limit(logger: logging.Logger) -> int:
    """The limit, or the default if the environment says something absurd.

    A bad value used to travel a long way: `at_capacity` caught it and answered
    "not at capacity", silently removing the limit altogether. Falling back to
    the default and saying so is the only behaviour that is wrong in neither
    direction.
    """
    try:
        return max_concurrent_syncs()
    except (TypeError, ValueError):
        logger.error(
            "CONNECTOR_SYNC_MAX_CONCURRENT=%r is not a number; using 8",
            os.getenv("CONNECTOR_SYNC_MAX_CONCURRENT"),
        )
        return 8


def stop_wait_sec(logger: logging.Logger | None = None) -> float:
    """How long a delete or a disable waits for a running sync to stop.

    Parsed per call, never at import: a malformed value used to raise while the
    module loaded and keep the connector service from starting at all.
    """
    raw = os.getenv("CONNECTOR_SYNC_DELETE_STOP_WAIT_SEC", "15")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value) or value < 0:
        if logger is not None:
            logger.error(
                "CONNECTOR_SYNC_DELETE_STOP_WAIT_SEC=%r is not a usable number of "
                "seconds; using 15", raw,
            )
        return 15.0
    return min(value, 600.0)


def _now_ms() -> int:
    return int(time.time() * 1000)


class Admission(Enum):
    """Why a sync may or may not start. Four answers, not a bool.

    The caller does genuinely different things with each: GRANTED runs it,
    AT_CAPACITY queues it, HELD_ELSEWHERE records intent for the current owner to
    hand back, and REFUSED_BY_STOP drops it because the user asked for exactly
    that. Collapsing any two of them loses a decision the caller has to make.
    """

    GRANTED = "granted"
    HELD_ELSEWHERE = "held_elsewhere"
    REFUSED_BY_STOP = "refused_by_stop"
    AT_CAPACITY = "at_capacity"


@dataclass
class SyncLease:
    """One connector's claim on being synced, for the lifetime of that sync.

    `lost` and `stop_requested` may be set from another thread via
    `call_soon_threadsafe`, so they must be created on the loop that awaits them.

    `task` is the running sync, once one has been spawned. It is here so the
    claim and the handle share a lifetime; nothing may consult it to decide
    whether a sync is allowed to start.
    """

    connector_id: str
    token: str
    acquired_at_ms: int
    org_id: str | None = None
    task: asyncio.Task | None = None
    lost: asyncio.Event = field(default_factory=asyncio.Event)
    stop_requested: asyncio.Event = field(default_factory=asyncio.Event)
    stop_requested_at_ms: int | None = None
    #: Set when the coordinator releases this lease: the moment this run stops
    #: counting as running, even if a newer run for the same connector starts.
    ended: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def lease_key(self) -> str:
        return f"{_LEASE_PREFIX}{self.connector_id}"

    @property
    def stop_key(self) -> str:
        return f"{_STOP_PREFIX}{self.connector_id}"

    async def wait_aborted(self) -> None:
        """Resolve as soon as the sync must stop, for either reason."""
        waiters = [
            asyncio.ensure_future(self.lost.wait()),
            asyncio.ensure_future(self.stop_requested.wait()),
        ]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()


class LocalSyncCoordinator:
    """One process, so a dict is an exact answer.

    `begin` declines only on capacity. Everything that would need to see other
    processes is deliberately inert: `peek_many` answers "nothing is live",
    which is not the same as knowing nothing is, so `reports_liveness` is False
    and callers that would act destructively on that answer must check it.
    """

    reports_liveness = False

    _TOKEN = "local"

    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger
        self.instance_id = process_identity()
        self.ttl_sec = 0
        self.heartbeat_sec = 0
        self._held: dict[str, SyncLease] = {}
        # Each sync logs its own sync_run.start and sync_run.end.
        self._tasks = SyncTaskManager(label="Sync", lifecycle_level=logging.DEBUG)
        #: Set once shutdown starts cancelling syncs, so their finalizers do not
        #: hand back requests the next boot's resume will start anyway.
        self.shutting_down = False

    async def begin(
        self,
        connector_id: str,
        *,
        org_id: str | None = None,
        message_ts_ms: int | None = None,
    ) -> tuple[Admission, SyncLease | None]:
        if connector_id in self._held:
            return Admission.HELD_ELSEWHERE, None
        if len(self._held) >= _safe_limit(self.logger):
            return Admission.AT_CAPACITY, None
        lease = SyncLease(
            connector_id=connector_id,
            token=self._TOKEN,
            acquired_at_ms=_now_ms(),
            org_id=org_id,
        )
        self._held[connector_id] = lease
        return Admission.GRANTED, lease

    async def end(self, lease: SyncLease) -> bool:
        if self._held.get(lease.connector_id) is lease:
            del self._held[lease.connector_id]
        self._tasks.deregister(lease.connector_id, lease.task)
        lease.ended.set()
        return True

    async def cancel_and_wait(self, connector_id: str) -> None:
        await self._tasks.cancel_sync(connector_id)

    async def spawn(
        self, lease: SyncLease, coro: Coroutine
    ) -> asyncio.Task | None:
        task = await self._tasks.start_if_idle(lease.connector_id, coro)
        lease.task = task
        return task

    def is_running_here(self, connector_id: str) -> bool:
        # `_held` as well as `_tasks`: begin() takes the lease, but spawn() only
        # happens after _ensure_connector has done OAuth and HTTP. Asking only
        # about tasks answers "nothing is running" for seconds after admission,
        # which silently dropped a Stop issued in that window.
        return connector_id in self._held or self._tasks.is_running(connector_id)

    def lease_here(self, connector_id: str) -> SyncLease | None:
        """The lease of the sync now holding this connector in this process, if any."""
        return self._held.get(connector_id)

    async def is_running(self, connector_id: str) -> bool:
        return self.is_running_here(connector_id)

    async def peek(self, connector_id: str) -> str | None:
        """One process, so "running elsewhere" is always None."""
        return None

    def running_count(self) -> int:
        return len(self._held)

    async def request_stop(self, connector_id: str) -> bool:
        # Signal the lease rather than cancel the task. run_sync_task watches it,
        # aborts the sync, and still runs its finalizer -- whether it is mid-run,
        # admitted but not yet spawned, or spawned but not yet stepped. A task
        # cancelled before its first step never enters run_sync_task at all, so
        # the finalizer never ran and the lease was held until restart.
        lease = self._held.get(connector_id)
        if lease is not None:
            # The latest stop, not the first: a request made between two stops of
            # a sync slow to wind down was otherwise kept and re-issued after it.
            lease.stop_requested_at_ms = _now_ms()
            lease.stop_requested.set()
            return True
        return self._tasks.request_stop(connector_id)

    async def peek_many(self, connector_ids: Iterable[str]) -> set[str]:
        return set()

    async def recorded_stops(self, connector_ids: Iterable[str]) -> dict[str, int]:
        return {}

    async def try_claim_once(self, name: str, ttl_ms: int) -> bool:
        """Always granted: one process, so there is no one to race."""
        return True

    def active_keys(self) -> list[str]:
        # Admitted-but-not-spawned counts: the vector-store rebuild gate reads
        # this, and a sync in its full-sync prep has a lease but no task yet.
        return sorted(set(self._held) | set(self._tasks.active_keys()))

    def drain_budget(self) -> int:
        """Free slots here, which in one process is exactly how many can start."""
        return max(0, _safe_limit(self.logger) - len(self._held))

    def held_since_ms(self, connector_id: str) -> int | None:
        """When the sync now holding this connector was admitted, if one is."""
        lease = self._held.get(connector_id)
        return lease.acquired_at_ms if lease is not None else None

    def stopped_at_ms(self, connector_id: str) -> int | None:
        """When a stop was asked of the sync now holding this connector, if one was."""
        lease = self._held.get(connector_id)
        return lease.stop_requested_at_ms if lease is not None else None

    async def cancel_all(self) -> None:
        self.shutting_down = True
        await self._tasks.cancel_all()

    async def stop(self) -> None:
        return None


class SyncCoordinator(Protocol):
    """What the start path needs, whichever implementation supplies it.

    A Protocol rather than a union: an alternative implementation may not be
    importable in this build, so a union naming it would not resolve.
    """

    #: False when the coordinator cannot tell a live sync from a stale status,
    #: which anything acting destructively on `peek_many` has to check first.
    reports_liveness: bool
    #: Logged at startup; 0 means leases never expire (one process).
    ttl_sec: int
    heartbeat_sec: int
    instance_id: str

    async def begin(
        self,
        connector_id: str,
        *,
        org_id: str | None = None,
        message_ts_ms: int | None = None,
    ) -> tuple[Admission, "SyncLease | None"]: ...
    async def end(self, lease: "SyncLease") -> bool: ...
    async def spawn(
        self, lease: "SyncLease", coro: Coroutine
    ) -> "asyncio.Task | None": ...
    def is_running_here(self, connector_id: str) -> bool: ...
    def lease_here(self, connector_id: str) -> "SyncLease | None": ...
    async def is_running(self, connector_id: str) -> bool: ...
    def running_count(self) -> int: ...
    async def request_stop(self, connector_id: str) -> bool: ...
    async def cancel_and_wait(self, connector_id: str) -> None: ...
    async def peek_many(self, connector_ids: Iterable[str]) -> set[str]: ...
    #: When a stop was last recorded (epoch ms) for those of these connectors that have one, while it is kept.
    async def recorded_stops(self, connector_ids: Iterable[str]) -> dict[str, int]: ...
    async def try_claim_once(self, name: str, ttl_ms: int) -> bool: ...
    def active_keys(self) -> list[str]: ...
    async def cancel_all(self) -> None: ...
    async def stop(self) -> None: ...


class _Registry:
    """Process-wide coordinator, set once at startup by whichever entrypoint runs."""

    coordinator: SyncCoordinator | None = None


def set_coordinator(coordinator: SyncCoordinator) -> None:
    _Registry.coordinator = coordinator


def get_coordinator() -> SyncCoordinator | None:
    """The process's coordinator, or None before startup has wired one."""
    return _Registry.coordinator
