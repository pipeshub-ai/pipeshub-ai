"""One boot resume per connector across the connector-service processes.

Every process runs the same startup, so a rolling deploy resumed each connector once per process: a second full sync a few
minutes after the first. Nothing else excludes two processes here: the open source sync coordinator is per process, and any
lease on the sync itself only separates runs that overlap. This claim is the exclusion for the boot resume, and only for it.
A sync a user starts, or a schedule starts, never passes through it.

What the store holds for a connector (Redis keys on one hash tag, or ``platform.kv_entries`` rows on PostgreSQL):

- ``lease``: the claim's fencing token. Its holder renews it (one batched renew for all its holders) while it works.
- ``pending``: ``token:stamp`` plus the time of the last renew, written in the same step as the lease. A claim finds it and
  answers HELD while the lease is live. A pending whose lease is gone and whose renew is older than ``lease + grace`` is
  LAPSED: its holder died or stalled somewhere between the claim and the start, and the claimer decides, from the connector's
  row, whether that start happened (``confirm``) or not (``adopt``).
- ``done``: the confirmed marker: the stamp of a resume that really started. It outlives the lease for the rollout window.
- ``licences``: the tokens whose start event the consumer may still redeem. The consumer redeems the token in the store, once,
  before it starts a run; an adopt takes the old holder's token out of the set in the same atomic step that checks it, so a
  stalled holder's late event and the takeover's start are never both honoured.

Every comparison of times is made by the store, on its own clock (Redis ``TIME``, PostgreSQL ``clock_timestamp()``): no pod's
clock takes part in a decision. A pod's boot time is the store's time read when the store is opened.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import heapq
import logging
import os
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from app import platform_events
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.messaging.config import RedisConfig

DEFAULT_LEASE_SECONDS = 120
DEFAULT_WINDOW_SECONDS = 600
DEFAULT_WAIT_MAX_SECONDS = 1800
# A start that was licensed (claimed) and not seen in the row is taken over after the lease plus this: the start budget and
# the publish-to-first-write lag of the consumer.
TAKEOVER_GRACE_SECONDS = 120
OWED_ALWAYS = 2**62  # an interruption later than any marker: the marker never skips it
CLAIM_PG_POOL = 3  # connections of the claim's own PostgreSQL pool (one lane renews, the others claim and finish)
_REDIS_RENEW_CALLS = 4
_REDIS_WORK_CALLS = 28
_CALL_SECONDS = 2.0  # one reply on the wire, and the wait for a connector's advisory lock
_REDIS_CALL_BACKSTOP_SECONDS = 15.0
_PG_CALL_SECONDS = 30.0
_HEALTH_CHECK_SECONDS = 15.0
_PG_HEALTH_CHECK_SECONDS = 60.0  # a new pool is several round trips: a slow server takes a while to open
_TRIP_AFTER = 3
_PROBE_EVERY_SECONDS = 5.0
OPEN_RETRY_SECONDS = 5.0
_OPEN_WARN_EVERY_SECONDS = 300.0
_OPEN_WARNED = [-1e9]  # monotonic time of the last "cannot be opened" line
_MAX_CONNECTORS_IN_FLIGHT = 32  # connectors between their claim and their finish at once (``ResumeClaim.admission``)
_ASK_PAUSES = (0.5, 1.0, 2.0, 5.0)
_SHUTDOWN_GIVE_BACK_SECONDS = 2.0
ERROR_AFTER_SECONDS = 60.0
ERROR_EVERY_SECONDS = 600.0

_STATUS_RUNNING = ("SYNCING", "FULL_SYNCING")
_STATUS_QUEUED = "QUEUED"
ROW_GONE = "GONE"  # the connector was deleted since the boot traversal read it


class StartOutcome(Enum):
    """What became of a connector's start at boot. Only the first two are recorded as resumed."""

    STARTED = "started"
    # No start was wanted: the MANUAL strategy with nothing owed.
    NOT_REQUESTED = "not_requested"
    # Something else already serves the connector (a run in flight, a stop the user asked for, a peer that took this resume
    # over). Nothing recorded and nothing flagged: a flag would make that run repeat.
    COVERED = "covered"
    # Admission was at capacity. The start path already queued the connector and flagged it.
    QUEUED = "queued"
    # The start was wanted and broke after the connector was built (no dispatcher, publish failed): the caller queues the
    # connector so the drain picks it up.
    FAILED = "failed"
    # The connector could not be built (bad credentials, source down). Logged and left alone.
    NOT_BUILT = "not_built"

    @property
    def counts_as_resumed(self) -> bool:
        return self in (StartOutcome.STARTED, StartOutcome.NOT_REQUESTED)


class StoreUnavailable(Exception):
    """The store could not answer this call (an error, a timeout, or it is shut). Nothing is known about what it did."""

    def __init__(self, *, shut: bool = False, busy: bool = False) -> None:
        super().__init__("resume claim store unavailable")
        self.shut = shut
        self.busy = busy


@dataclass(frozen=True)
class ClaimResult:
    kind: str  # "done" | "held" | "lapsed" | "acquired"
    stamp: int = 0
    token: str = ""  # lapsed: the token that holds the pending licence


@dataclass(frozen=True)
class RowView:
    """What the claim reads of a connector's row."""

    status: str = "IDLE"
    flagged: bool = False  # pendingResync or pendingFullSync
    last_started_ms: int = 0  # lastSyncStartedAtTimestamp: on the store's clock, or (``start_unknown``) on the pod clock that wrote it
    updated_ms: int = 0  # updatedAtTimestamp: a running sync's heartbeat (the store's clock)
    leased: bool | None = None  # a sync lease is held for it (the coordinator's word); None: the coordinator cannot say
    heartbeat_pod: bool = False  # ``updated_ms`` was written from a pod clock (the writer did not know the store's clock): not comparable
    hb_seen_value: int = 0  # the heartbeat value a reader recorded on the row ...
    hb_seen_at_ms: int = 0  # ... and when, on the store's clock (the observation that declares a pod-clock heartbeat dead)
    start_unknown: bool = False  # ``last_started_ms`` was written from a pod clock: it only says "about then" (see ``UNKNOWN_START_SKEW_SECONDS``)
    started_raw_ms: int = 0  # lastSyncStartedAtTimestamp exactly as the row holds it (``last_started_ms`` may be a corrected reading of it)


def _seconds(name: str, default: int, logger: logging.Logger) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
        if value < 1:
            raise ValueError
        return value
    except ValueError:
        logger.error("%s=%r is not a positive number of seconds; using %d", name, raw, default)
        return default


def resume_without_claim() -> bool:
    """The operator's override: resume every connector without a claim (the store cannot be fixed)."""
    return os.getenv("CONNECTOR_RESUME_WITHOUT_CLAIM", "").strip().lower() in ("1", "true", "yes", "on")


class _Process:
    """What one connector-service process knows about the claim store's clock. A process has one (``_PROCESS``); the model gives each
    simulated pod its own through ``_PROCESS_VAR``, so a peer cannot read another pod's memory, as in production."""

    def __init__(self) -> None:
        self.started = time.monotonic()  # the process start, on the monotonic clock
        self.active: ResumeClaimStore | None = None  # the store this process's consumers redeem against and read the clock from
        self.pending = False  # a store is wanted but not decided: the pod's clock is the only one
        self.own_clock = False  # run on the operator's override, with no claim store at all: the pod's clock is the only one for good
        self.pod_clock_starts: dict[str, tuple[int, int]] = {}  # connector -> (the value written, that moment without any store offset)


_PROCESS = _Process()
_PROCESS_VAR: contextvars.ContextVar[_Process] = contextvars.ContextVar("resume_claim_process", default=_PROCESS)


def _p() -> _Process:
    return _PROCESS_VAR.get()


def boot_reference_ms(store_ms: int, age_seconds: float | None = None) -> int:
    """This process's boot on the store's clock: the store's time now less the process's age. The store opens some time after
    the process started (consumers and the drain run in that gap); a run they start counts as "since this boot"."""
    age = time.monotonic() - _p().started if age_seconds is None else age_seconds
    return int(store_ms - max(0.0, age) * 1000)


def _loop_time() -> float:
    return asyncio.get_running_loop().time()


def _spawn(coro: Any, name: str, logger: logging.Logger) -> asyncio.Task:  # noqa: ANN401
    """A task of the claim's own: no org of the caller is carried over, a strong reference is the caller's, and an
    exception is logged."""
    from app.core.org_context import spawn_detached

    task = spawn_detached(coro, name=name)

    def _done(t: asyncio.Task) -> None:
        if not t.cancelled() and t.exception() is not None:
            error_class.log_failure(
                logger, "resume_claim.task_failed", t.exception(), level=logging.ERROR, include_error_text=False, resume_task=name
            )

    task.add_done_callback(_done)
    return task


# --- the store's clock, for the stamps pods write -----------------------------------------------------------------------


def set_active_store(store: ResumeClaimStore | None) -> None:
    """The store this process's consumers redeem against and read the store's clock from."""
    _p().active = store


def active_store() -> ResumeClaimStore | None:
    return _p().active


def coordination_now_ms() -> int:
    """Now on the claim store's clock (the pod's wall clock moved by the offset last measured against the store); the pod's
    own clock when no store is in use. A run's start is stamped with it, so "started after this boot" is the store's
    clock on both sides."""
    store = _p().active
    return int(time.time() * 1000) + (store.clock_offset_ms if store is not None else 0)


# A claim store that is wanted but not yet decided (open, or known not to be needed): until then this process has no store clock, and
# a stamp the resume decision reads (a run's start) written from the pod's clock is untrusted. The stamps made in that window are
# remembered, and the decision reads them on the store's clock (``started_on_store_clock``); the stored value is not rewritten.


def expect_store() -> None:
    """The claim store's open has begun: until it answers (or turns out to be unneeded) the pod's clock is the only one."""
    _p().pending = True


def store_decided() -> None:
    """The store is open, or this mode needs none: the clock of ``coordination_now_ms`` is final."""
    _p().pending = False


def own_clock_only() -> None:
    """This process runs without a claim store (the operator's override): its clock is the only one it will ever have, so what it stamps
    says so (the start and the heartbeat are marked ``pod``) and a peer that has a store never judges them by their timestamps."""
    _p().own_clock = True


def store_clock_ready() -> bool:
    return not _p().pending


START_CLOCK = "syncStartClock"  # "pod": lastSyncStartedAtTimestamp was written before this process knew the store's clock; "store": on it
START_AT_STORE = "syncStartedAtStore"  # the same start time on the store's clock, written next to the original once it is known
HB_CLOCK = "syncHeartbeatClock"  # "pod": updatedAtTimestamp of a running row was written before its writer knew the store's clock; "store": on it
HB_SEEN_VALUE = "syncHeartbeatSeen"  # a reader's note: the pod-clock heartbeat value it saw ...
HB_SEEN_AT = "syncHeartbeatSeenAt"  # ... and the store's time then. A heartbeat that is still that value a stale window later is dead, on no pod's clock.
START_AT_STORE_FOR = "syncStartedAtStoreFor"  # the ``lastSyncStartedAtTimestamp`` that ``syncStartedAtStore`` belongs to (a later run's start is not it)
# A start written from a pod clock says "about then": another pod's clock may differ from the writer's by this much and the decision
# still holds (a start that is no later than this before a boot counts as since that boot). The mark only says that; whether the run
# is alive is the lease or the heartbeat, as for any row. Pods whose clocks are further apart than this are outside the contract.
UNKNOWN_START_SKEW_SECONDS = 600
# The supported envelope: every pod's clock within this of the claim store's (NTP-synced hosts). Two pods inside it are within twice of each other,
# which is what ``UNKNOWN_START_SKEW_SECONDS`` allows. A pod that measures more logs an ERROR, exports a gauge and degrades ``boot_resume`` health.
CLOCK_ENVELOPE_SECONDS = 300


def run_start_stamp(connector_id: str) -> int:
    """The time a run's start is stamped with: the store's clock. Made before the store's clock is known (the store is still
    opening, or down), it is the pod's: that is remembered, and the row is marked (``start_clock_fields``) so that every pod reads it
    as "started, time unknown" and none resumes the connector for it. The stamp itself is not rewritten (the heartbeat is keyed on it)."""
    now = coordination_now_ms()
    if _p().pending or _p().own_clock:
        store = _p().active
        _p().pod_clock_starts[connector_id] = (now, now - (store.clock_offset_ms if store is not None else 0))
    else:
        _p().pod_clock_starts.pop(connector_id, None)
    return now


def start_clock_fields(connector_id: str, stamp: int) -> dict[str, Any]:
    """The row fields that say which clock ``stamp`` (a start time written now) is on."""
    got = _p().pod_clock_starts.get(connector_id)
    clock = "pod" if got is not None and got[0] == stamp else "store"
    return {START_CLOCK: clock, START_AT_STORE: None, START_AT_STORE_FOR: None, HB_CLOCK: clock, HB_SEEN_VALUE: None, HB_SEEN_AT: None}


def heartbeat_fields() -> dict[str, Any]:
    """The row fields for a heartbeat written now: which clock it is on (the pod's while this process does not know the store's)."""
    if _p().pending or _p().own_clock:
        return {HB_CLOCK: "pod"}
    return {HB_CLOCK: "store", HB_SEEN_VALUE: None, HB_SEEN_AT: None}


def heartbeat_is_on_an_unknown_clock(doc: dict[str, Any]) -> bool:
    """The row's heartbeat is on the store's clock and this process does not know that clock (yet): its age cannot be told here, so whoever
    is about to start a run over it takes the run for alive. The stale repair judges it later."""
    return doc.get(HB_CLOCK) == "store" and heartbeat_fields()[HB_CLOCK] == "pod"


def heartbeat_observed_dead(updated_ms: int, seen_value: int, seen_at_ms: int, store_now_ms: int, stale_ms: int) -> bool:
    """A pod-clock heartbeat is dead when a reader noted this same value on the store's clock a whole stale window ago and it has not moved:
    a local observation on the store's clock, so no pod's clock decides."""
    return bool(seen_at_ms) and seen_value == updated_ms and store_now_ms - seen_at_ms > stale_ms


def uncorrected_pod_clock_start(connector_id: str) -> tuple[int, int] | None:
    return _p().pod_clock_starts.get(connector_id)


def pod_clock_starts() -> dict[str, tuple[int, int]]:
    return dict(_p().pod_clock_starts)


def forget_pod_clock_start(connector_id: str, written: int) -> None:
    got = _p().pod_clock_starts.get(connector_id)
    if got is not None and got[0] == written:
        del _p().pod_clock_starts[connector_id]


def reset_pod_clock_state() -> None:
    """Back to a process that has not begun opening a store (tests)."""
    store_decided()
    _p().own_clock = False
    STATUS.clock_skew_s = None
    STATUS._skew_logged_at = None
    _p().pod_clock_starts.clear()


async def redeem_licence(connector_id: str, token: str) -> bool | None:
    """The consumer's redeem of a start event's licence: True (valid, now spent), False (unknown or revoked: drop the
    event), None (the store cannot answer: redeliver the event)."""
    store = _p().active
    if store is None:
        return None
    try:
        return await store.redeem(connector_id, token)
    except StoreUnavailable:
        return None


BOOT_RESUME_TOKEN = "bootResumeToken"


#: ``begin_licence``'s answer when the row shows a run that is alive: nothing is begun, and the catch-up the event carried is recorded
#: on the row (``pendingResync``), so that run's own finish runs the connector once more.
LIVE_RUN = "live_run"

#: The run a phase-B decision judged dead, as the row showed it: (lastSyncStartedAtTimestamp, updatedAtTimestamp). Set by the claim around
#: the publish; the event it publishes carries it, and ``begin_licence`` lets a licence begin over exactly that run and over no other
#: running row. (The decision knew things the row cannot show, such as a lapsed sync lease.)
JUDGED_RUN: contextvars.ContextVar[tuple[int, int] | None] = contextvars.ContextVar("resume_judged_run", default=None)

_BEGIN_ATTEMPTS = 4
_LOG = logging.getLogger(__name__)

#: The start time each licence's fence wrote on its row, by connector: (token, start). ``release_licence`` gives the running status back only
#: while the row still shows that start (a newer ordinary run keeps the token, as the upsert merges omitted fields, and owns the status).
_FENCED_START: dict[str, tuple[str, int]] = {}


async def owe_catch_up_on_live_run(graph_provider: Any, connector_id: str, doc: dict[str, Any]) -> bool:  # noqa: ANN401
    """Record, on the row, the catch-up a live run owes: ``pendingResync``, as a compare-and-set on the run the row shows (its status and
    its start), so the flag can never land on a row whose run ended or was replaced in the meantime. The run's finish hands the flag back
    (``sync_runner._reissue_pending_resync``); a run that dies leaves it for the stale repair and the next boot.

    A run a person asked to stop owes nothing: the flag would start again what they just stopped. The stop mark is part of the
    compare-and-set, so a stop that lands after ``doc`` was read refuses the write (``sync_runner.record_stop``).

    True when nothing is left to record (written, or stopped); False when the row moved: read it again."""
    from app.config.constants.arangodb import CollectionNames
    from app.connectors.core.constants import ConnectorStateKeys
    from app.connectors.core.sync.sync_runner import (
        SYNC_STOP_REQUESTED_FOR,
        stop_was_requested,
    )

    if stop_was_requested(doc):
        return True
    return bool(await graph_provider.update_node_fields_if_match(
        connector_id, CollectionNames.APPS.value, {ConnectorStateKeys.PENDING_RESYNC: True},
        {
            "status": doc.get("status"),
            ConnectorStateKeys.LAST_SYNC_STARTED_AT: doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT),
            SYNC_STOP_REQUESTED_FOR: doc.get(SYNC_STOP_REQUESTED_FOR),
        },
    ))


class QueueResult(Enum):
    """What ``queue_behind_run`` did with a request that could not start now."""

    QUEUED = "queued"  # the row is QUEUED and flagged: the drain starts it when a slot frees
    OWED = "owed"  # a live run is on the row: the catch-up is recorded there (or already was), nothing is queued
    STOPPED = "stopped"  # a person asked to stop the run the row shows: nothing is recorded, nothing is queued
    GONE = "gone"  # the connector was deleted
    DELETING = "deleting"  # being deleted, disabled or signed out: no start would ever run it
    NOT_OWED = "not_owed"  # a boot resume whose interrupted full sync is no longer owed
    UNKNOWN = "unknown"  # the row could not be read, or never held still: the caller handles it as a failed write


#: A running row whose heartbeat is on a clock this process does not know (the store's, still pending) is judged dead only once it is
#: this much older than the stale window on this pod's own clock: the window plus twice the supported clock envelope.
_UNKNOWN_CLOCK_EXTRA_SECONDS = 2 * CLOCK_ENVELOPE_SECONDS


def sole_process_holds_no_run(connector_id: str) -> bool:
    """One connectors process runs syncs (no other replica, worker or executor), and it holds no run of this connector: a running row is then a
    ghost (a failed write of IDLE, a prep that did not give the status back), since no other process can be running it. The local lease
    is the proof; a process that cannot rule out another one proves nothing."""
    from app.connectors.core.sync.sync_coordinator import (
        connector_processes,
        get_coordinator,
    )
    from app.edition_services import max_connector_workers, sync_executor_enabled

    if connector_processes(max_connector_workers()) != 1 or sync_executor_enabled():
        return False
    coordinator = get_coordinator()
    return coordinator is not None and not coordinator.is_running_here(connector_id)


def _running_row_is_dead(doc: dict[str, Any], connector_id: str) -> bool:
    """The repair's rule (``sync_runner.run_looks_dead``), without its this-pod shortcut, plus two bounds the repair does not need: the proof
    of a sole process, and a pod-clock reading of a heartbeat while this process does not know the store's clock (never "alive for ever")."""
    from app.connectors.core.sync.sync_runner import run_looks_dead, stale_sync_after_ms
    from app.edition_services import max_connector_workers, sync_executor_enabled
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    if sole_process_holds_no_run(connector_id):
        return True
    if heartbeat_fields()[HB_CLOCK] == "pod":
        # This process does not know the store's clock (it is pending, or the process runs without a store): a row's heartbeat, written
        # on either clock, cannot be aged exactly. Nobody notes a pod-clock heartbeat while the store is pending, so without this bound
        # such a row would be alive for ever.
        stale_ms = stale_sync_after_ms(_LOG) + _UNKNOWN_CLOCK_EXTRA_SECONDS * 1000
        return get_epoch_timestamp_in_ms() - int(doc.get("updatedAtTimestamp") or 0) > stale_ms
    return run_looks_dead(doc, coordination_now_ms(), _LOG, workers=max_connector_workers(), sync_executor=sync_executor_enabled())


def _queued_fields(doc: dict[str, Any], *, full_sync: bool, dead_run: bool) -> dict[str, Any]:
    from app.config.constants.arangodb import AppStatus
    from app.connectors.core.constants import ConnectorStateKeys
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    now = get_epoch_timestamp_in_ms()
    fields: dict[str, Any] = {ConnectorStateKeys.PENDING_RESYNC: True, "status": AppStatus.QUEUED.value, "updatedAtTimestamp": now}
    if not (doc.get("status") == AppStatus.QUEUED.value and doc.get("queuedAtTimestamp")):
        fields["queuedAtTimestamp"] = now  # arrival order for the drain: only on entry, a bounced connector keeps its place
    if full_sync or doc.get("status") == AppStatus.FULL_SYNCING.value:
        fields[ConnectorStateKeys.PENDING_FULL_SYNC] = True  # a dead full sync's prep removed the sync points: only a full sync cleans up
    if dead_run:
        fields["isLocked"] = False  # as ``sync_runner.repair_stale_sync`` leaves a dead run's row
    return fields


def _note_refused(logger: logging.Logger, doc: dict[str, Any], reason: str, trigger: str) -> None:
    from app.utils.logging_fields import log_event

    # A full sync that met a live run is the one refusal that loses part of what was asked: the catch-up is recorded, the full sync is not.
    level = logging.WARNING if reason == "live_run_full_not_recorded" else logging.INFO
    log_event(logger, "sync_start.refused", level=level, reason=reason, trigger=trigger)
    platform_events.emit("connector.sync.start_refused", connector=str(doc.get("type") or "unknown"), reason=reason, trigger=trigger)


async def queue_behind_run(
    graph_provider: Any, connector_id: str, *, full_sync: bool = False, boot_resume: bool = False,  # noqa: ANN401
    logger: logging.Logger | None = None, trigger: str = "event",
) -> QueueResult:
    """Record that a request to sync could not start now, without disturbing a run that is in progress.

    The writers of QUEUED used to overwrite the row whatever it showed. A live run's heartbeat is a compare-and-set on its status and
    start, so the overwrite made the heartbeat fail and stopped the run, and when a slot freed the drain started a second run beside it.
    Here the row is read and the write is a compare-and-set on what was read, in up to ``_BEGIN_ATTEMPTS`` rounds:

    - gone, deleting, disabled or signed out: nothing is written;
    - a run a person asked to stop: nothing is written;
    - running and not dead: the catch-up is recorded on the run (``owe_catch_up_on_live_run``; skipped when the flag is already set), and no
      QUEUED is written;
    - running and dead: QUEUED, as a compare-and-set on the status, the start, the heartbeat and the stop mark as read, so a heartbeat or a
      stop that lands after the judgement refuses it. A dead full sync is queued as a full sync, as the repair leaves it;
    - not running: QUEUED, as a compare-and-set on the status and the start as read.

    A full sync asked for over a live run is not recorded (the catch-up is, as an incremental one): a new write of ``pendingFullSync`` on a
    live row is a decision of its own. It is logged at WARNING and counted (``live_run_full_not_recorded``). ``trigger`` (``event``, ``boot``,
    ``failed_start``) splits the count by the caller. A store error is answered UNKNOWN, never raised.
    """
    log = logger or _LOG
    try:
        return await _queue_rounds(graph_provider, connector_id, full_sync=full_sync, boot_resume=boot_resume, log=log, trigger=trigger)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        error_class.log_failure(log, "sync_start.queue_write_failed", e, level=logging.WARNING, include_error_text=False, connector_id=connector_id)
        return QueueResult.UNKNOWN


async def _queue_rounds(
    graph_provider: Any, connector_id: str, *, full_sync: bool, boot_resume: bool, log: logging.Logger, trigger: str,  # noqa: ANN401
) -> QueueResult:
    from app.config.constants.arangodb import CollectionNames
    from app.connectors.core.constants import ConnectorStateKeys
    from app.connectors.core.sync.sync_runner import (
        SYNC_STOP_REQUESTED_FOR,
        resumes_interrupted_full_sync,
        stop_was_requested,
    )

    for _ in range(_BEGIN_ATTEMPTS):
        try:
            doc = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            error_class.log_failure(log, "sync_start.queue_read_failed", e, level=logging.WARNING, include_error_text=False, connector_id=connector_id)
            return QueueResult.UNKNOWN
        if not isinstance(doc, dict):
            return QueueResult.GONE
        if (
            doc.get(ConnectorStateKeys.IS_ACTIVE) is False or doc.get(ConnectorStateKeys.IS_AUTHENTICATED) is False
            or doc.get("status") == "DELETING"
        ):
            return QueueResult.DELETING
        if boot_resume and not resumes_interrupted_full_sync(doc):
            return QueueResult.NOT_OWED
        running = doc.get("status") in _STATUS_RUNNING
        expected: dict[str, Any] = {"status": doc.get("status"), ConnectorStateKeys.LAST_SYNC_STARTED_AT: doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT)}
        dead = False
        if running:
            if stop_was_requested(doc):
                _note_refused(log, doc, "live_run_stopped", trigger)
                return QueueResult.STOPPED
            dead = _running_row_is_dead(doc, connector_id)
            if not dead:
                if doc.get(ConnectorStateKeys.PENDING_RESYNC) is True or await owe_catch_up_on_live_run(graph_provider, connector_id, doc):
                    _note_refused(log, doc, "live_run_full_not_recorded" if full_sync else "live_run_recorded", trigger)
                    return QueueResult.OWED
                continue  # the row moved while it was read: ask again
            expected["updatedAtTimestamp"] = doc.get("updatedAtTimestamp")
            expected[SYNC_STOP_REQUESTED_FOR] = doc.get(SYNC_STOP_REQUESTED_FOR)
        if await graph_provider.update_node_fields_if_match(
            connector_id, CollectionNames.APPS.value, _queued_fields(doc, full_sync=full_sync, dead_run=dead), expected,
        ):
            return QueueResult.QUEUED
    return QueueResult.UNKNOWN  # the row never held still


async def begin_licence(
    graph_provider: Any, connector_id: str, token: str, status: str, over_run: tuple[int, int] | None = None,  # noqa: ANN401
) -> bool | str | None:
    """The fence at the first side effect of a licensed start: the run's first status write, made as a compare-and-set on the
    connector's row keyed by the licence token, before the full-sync prep and before the run is spawned.

    True: this delivery began the licence (the row now shows ``status``, the start time on the store's clock and the token).
    False: another delivery already did (a redelivery after a completed start, a zombie consumer and its successor race on one row,
    exactly one wins): drop the event. ``LIVE_RUN``: the row shows a run that is alive (a running status whose heartbeat is not stale,
    by the rule the stale repair uses), so nothing is begun; the catch-up is recorded on the row and the event is acked. The one running
    row a licence may begin over is the run the publisher judged dead (``over_run``, which the event carries). None: the row could not
    be read or written: redeliver. No pod clock is compared.

    The redeem is idempotent for the current token, so a redelivery always reaches this check; the row, not the store's marker,
    says whether the licence was used.

    A follow-up a finished run re-issues comes here too, with a token of its own (``SyncSpec.row_fence``) that no claim store knows:
    another run may have started where the consumer's process cannot see it, and the same row fence keeps the two apart."""
    from app.config.constants.arangodb import CollectionNames
    from app.connectors.core.base.data_processor.link_catchup import carried_stamp
    from app.connectors.core.constants import ConnectorStateKeys
    from app.connectors.core.sync.sync_runner import sync_progress_is_stale

    try:
        for _ in range(_BEGIN_ATTEMPTS):
            doc = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
            if not isinstance(doc, dict):
                return False  # the connector is gone
            current = doc.get(BOOT_RESUME_TOKEN)
            if current == token:
                return False
            now = coordination_now_ms()
            clock = heartbeat_fields()[HB_CLOCK]  # a follow-up's fence can run before (or without) a claim store
            if doc.get("status") in _STATUS_RUNNING:
                judged = over_run is not None and (int(doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT) or 0), int(doc.get("updatedAtTimestamp") or 0)) == tuple(over_run)
                if not judged and (heartbeat_is_on_an_unknown_clock(doc) or not sync_progress_is_stale(doc, now)):
                    if await owe_catch_up_on_live_run(graph_provider, connector_id, doc):
                        return LIVE_RUN
                    continue  # the row moved while it was read: ask again
            applied = await graph_provider.update_node_fields_if_match(
                connector_id,
                CollectionNames.APPS.value,
                {
                    "status": status, ConnectorStateKeys.LAST_SYNC_STARTED_AT: now, "updatedAtTimestamp": now, BOOT_RESUME_TOKEN: token,
                    START_CLOCK: clock, START_AT_STORE: None, START_AT_STORE_FOR: None,
                    HB_CLOCK: clock, HB_SEEN_VALUE: None, HB_SEEN_AT: None, **carried_stamp(doc, now),
                },
                {BOOT_RESUME_TOKEN: current, "status": doc.get("status"), ConnectorStateKeys.LAST_SYNC_STARTED_AT: doc.get(ConnectorStateKeys.LAST_SYNC_STARTED_AT), "updatedAtTimestamp": doc.get("updatedAtTimestamp")},
            )
            if applied:
                _FENCED_START[connector_id] = (token, now)
                return True
            again = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
            if not isinstance(again, dict) or again.get(BOOT_RESUME_TOKEN) != current:
                return False  # another delivery began a licence (or the connector went) between the read and the write
        return None  # the row never held still: redeliver
    except asyncio.CancelledError:
        raise
    except Exception:
        return None


async def release_licence(graph_provider: Any, connector_id: str, token: str) -> None:  # noqa: ANN401
    """A licensed start that failed after the row fence and asks for a redelivery: take the token off the row again and the row's running
    status with it (no run is behind it, and a running row with a fresh heartbeat is a live run to the fence), so the redelivery (which redeems
    the same licence) can begin it instead of finding its own token and being dropped, or a live-looking row. Compare-and-set on the token: a
    row another licence has taken since is left alone. Best effort: a failure here leaves the old behaviour (the redelivery is dropped
    and the stale-sync repair and the next boot recover the connector)."""
    from app.config.constants.arangodb import AppStatus, CollectionNames

    fenced = _FENCED_START.pop(connector_id, None)
    fenced_start = fenced[1] if fenced is not None and fenced[0] == token else None
    start_key = "lastSyncStartedAtTimestamp"
    with contextlib.suppress(Exception):
        doc = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
        if not isinstance(doc, dict) or doc.get(BOOT_RESUME_TOKEN) != token:
            return
        status = doc.get("status")
        if status in _STATUS_RUNNING and fenced_start is not None and doc.get(start_key) == fenced_start:
            # the status the fence wrote, on the start the fence wrote: given back, as a compare-and-set on the row as read
            updates = {BOOT_RESUME_TOKEN: None, "status": AppStatus.IDLE.value}
        else:
            # any other status (DELETING, QUEUED, IDLE, ...) or another run's start is not ours to write: only the token goes
            updates = {BOOT_RESUME_TOKEN: None}
        await graph_provider.update_node_fields_if_match(
            connector_id, CollectionNames.APPS.value, updates, {BOOT_RESUME_TOKEN: token, "status": status, start_key: doc.get(start_key)},
        )


# --- the state operators read (health, metrics, logs) --------------------------------------------------------------------


class BootResumeStatus:
    """The ``boot_resume`` component: its own registry, so the consumers' start cannot clear it."""

    def __init__(self) -> None:
        self.clock_skew_s: float | None = None  # |this process's clock - the claim store's| as last measured (not cleared by ``reset``)
        self._skew_logged_at: float | None = None
        self.reset()

    def note_clock_skew(self, offset_ms: int, logger: logging.Logger | None = None) -> None:
        """Called at every measure of the store's clock. Beyond ``CLOCK_ENVELOPE_SECONDS`` a pod-clock start can no longer be ordered
        (it can delay or skip a resume, and rarely cost one extra incremental catch-up of a finished webhook run): an ERROR (now, and
        every ``ERROR_EVERY_SECONDS`` while it lasts), a gauge, and a degraded ``boot_resume`` health with the reason."""
        self.clock_skew_s = abs(offset_ms) / 1000.0
        if self.clock_skew_s <= CLOCK_ENVELOPE_SECONDS:
            self._skew_logged_at = None
            return
        now = time.monotonic()
        if self._skew_logged_at is None or now - self._skew_logged_at >= ERROR_EVERY_SECONDS:
            self._skew_logged_at = now
            (logger or logging.getLogger(__name__)).error(
                "boot_resume.clock_skew: this pod's clock differs from the claim store's by %d s (supported: %d s); starts and heartbeats written from "
                "this pod before its store opened cannot be ordered reliably", int(self.clock_skew_s), CLOCK_ENVELOPE_SECONDS,
            )

    def skew_reason(self) -> str:
        return f"clock_skew: this pod's clock is {int(self.clock_skew_s or 0)} s from the claim store's (supported: {CLOCK_ENVELOPE_SECONDS} s)"

    def skewed(self) -> bool:
        return self.clock_skew_s is not None and self.clock_skew_s > CLOCK_ENVELOPE_SECONDS

    def reset(self) -> None:
        self.active = False
        self.remaining = 0  # connectors phase B has not decided yet
        self.waiters = 0
        self.store_shut_since: float | None = None
        self.oldest_pending_since: float | None = None
        self.unclaimed = False
        self.taken_over = 0
        self._last_error_log: float | None = None

    def state(self) -> str | None:
        if not self.active:
            return None
        if self.store_shut_since is not None:
            return "waiting_for_store"
        if self.remaining > 0 or self.waiters > 0:
            return "resuming"
        return None

    def health(self) -> dict | None:
        state = self.state()
        if self.skewed():
            return {
                "state": "degraded", "remaining": self.remaining, "waiting": self.waiters,
                "reason": self.skew_reason(),
            }
        if state is None:
            return None
        return {"state": state, "remaining": self.remaining, "waiting": self.waiters}


STATUS = BootResumeStatus()


def boot_resume_health() -> dict | None:
    return STATUS.health()


def publish_status_metrics() -> None:
    st = STATUS
    state = st.state()
    unfinished = float(st.remaining + st.waiters)
    platform_events.emit(
        "connector.boot_resume.measured",
        resuming=unfinished if state == "resuming" else 0.0,
        waiting_for_store=unfinished if state == "waiting_for_store" else 0.0,
        oldest_seconds=(_loop_time() - st.oldest_pending_since) if st.oldest_pending_since is not None and state else 0.0,
        unclaimed=st.unclaimed,
        clock_skew_seconds=float(st.clock_skew_s or 0.0),
        clock_skewed=st.skewed(),
    )


# --- lanes ----------------------------------------------------------------------------------------------------------------


class PrioLane:
    """``n`` slots; waiters are served by (priority, arrival)."""

    def __init__(self, n: int) -> None:
        self.free = max(1, n)
        self._q: list[tuple[int, int, asyncio.Future]] = []
        self._seq = 0

    @contextlib.asynccontextmanager
    async def slot(self, prio: int) -> AsyncIterator[None]:
        if self.free > 0 and not self._q:
            self.free -= 1
        else:
            fut = asyncio.get_running_loop().create_future()
            self._seq += 1
            entry = (prio, self._seq, fut)
            heapq.heappush(self._q, entry)
            try:
                await fut
            except BaseException:
                if fut.done() and not fut.cancelled():
                    self._release()  # the slot was handed to a waiter that is leaving
                raise
        try:
            yield
        finally:
            self._release()

    def _release(self) -> None:
        while self._q:
            _, _, fut = heapq.heappop(self._q)
            if not fut.done():
                fut.set_result(None)
                return
        self.free += 1


PRIO_RENEW, PRIO_FINISH, PRIO_CLAIM = 0, 1, 2


# --- the Redis scripts ----------------------------------------------------------------------------------------------------

_LUA_PRELUDE = """
-- TIME is a non-deterministic command: before Redis 7 a script that reads it and then writes must ask for
-- effects replication, or the server refuses it when lua-replicate-commands is off.
if redis.replicate_commands then redis.replicate_commands() end
local function now_ms() local t = redis.call('TIME') return t[1] * 1000 + math.floor(t[2] / 1000) end
local function fmt(n) return string.format('%d', n) end
local ALWAYS = 4611686018427387904
local function parse(p)
    if not p then return nil end
    local tok, stamp, renewed = string.match(p, '^([^:]*):([^:]*):([^:]*)$')
    return tok, stamp, tonumber(renewed)
end
"""
# KEYS: lease, pending, done, licences. ARGV: token, lease ms, owed-since, grace ms, ttl ms.
_CLAIM_LUA = _LUA_PRELUDE + """
local t = now_ms()
local owed = tonumber(ARGV[3])
local done = redis.call('GET', KEYS[3])
if done and owed <= tonumber(done) then return {'done', '0', '', fmt(t)} end
local ptok, pstamp, prenewed = parse(redis.call('GET', KEYS[2]))
local leased = redis.call('GET', KEYS[1])
if ptok then
    if ptok == ARGV[1] and leased == ARGV[1] then
        -- the same claim asked again (its reply was lost)
        redis.call('PEXPIRE', KEYS[1], ARGV[2])
        redis.call('SET', KEYS[2], ptok .. ':' .. pstamp .. ':' .. fmt(t), 'KEEPTTL')
        return {'acquired', pstamp, '', fmt(t)}
    end
    if leased then return {'held', '0', '', fmt(t)} end
    if t - prenewed > tonumber(ARGV[2]) + tonumber(ARGV[4]) then return {'lapsed', pstamp, ptok, fmt(t)} end
    return {'held', '0', '', fmt(t)}
end
if leased then return {'held', '0', '', fmt(t)} end
local stamp = t
if owed > 0 and owed < ALWAYS then stamp = owed end
redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
redis.call('SET', KEYS[2], ARGV[1] .. ':' .. fmt(stamp) .. ':' .. fmt(t), 'PX', ARGV[5])
redis.call('SADD', KEYS[4], ARGV[1])
redis.call('PEXPIRE', KEYS[4], ARGV[5])
return {'acquired', fmt(stamp), '', fmt(t)}
"""
# KEYS: lease, pending, done, licences. ARGV: old token, new token, lease ms, owed-since, ttl ms.
_ADOPT_LUA = _LUA_PRELUDE + """
local t = now_ms()
local ptok, pstamp = parse(redis.call('GET', KEYS[2]))
if not ptok then return {'none', '0', fmt(t)} end
if ptok == ARGV[2] then
    -- the same adopt asked again (its reply was lost)
    redis.call('PEXPIRE', KEYS[1], ARGV[3])
    return {'adopted', pstamp, fmt(t)}
end
if ptok ~= ARGV[1] or redis.call('EXISTS', KEYS[1]) == 1 then return {'none', '0', fmt(t)} end
local owed = tonumber(ARGV[4])
-- Taking the old licence out and finding it there is one step: a consumer redeeming it is either before this (the start is
-- made: confirm) or after it (its event is dropped). Both are never true.
local had = redis.call('SREM', KEYS[4], ARGV[1])
if had == 0 and owed ~= ALWAYS then return {'redeemed', '0', fmt(t)} end
local stamp = t
if owed > 0 and owed < ALWAYS then stamp = owed end
redis.call('SET', KEYS[1], ARGV[2], 'PX', ARGV[3])
redis.call('SET', KEYS[2], ARGV[2] .. ':' .. fmt(stamp) .. ':' .. fmt(t), 'PX', ARGV[5])
redis.call('SADD', KEYS[4], ARGV[2])
redis.call('PEXPIRE', KEYS[4], ARGV[5])
return {'adopted', fmt(stamp), fmt(t)}
"""
# KEYS: lease, pending, done. ARGV: old token, window ms.
_CONFIRM_LUA = _LUA_PRELUDE + """
local ptok, pstamp = parse(redis.call('GET', KEYS[2]))
if not ptok or ptok ~= ARGV[1] then return 0 end
local cur = redis.call('GET', KEYS[3])
if cur and tonumber(cur) >= tonumber(pstamp) then redis.call('PEXPIRE', KEYS[3], ARGV[2])
else redis.call('SET', KEYS[3], pstamp, 'PX', ARGV[2]) end
redis.call('DEL', KEYS[2])
if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('DEL', KEYS[1]) end
return 1
"""
# KEYS: lease, pending, done, licences, spent. ARGV: token, started (1/0), window ms, stamp (0: the pending record's).
# A licence a consumer already redeemed (``spent``) is a start made or in flight: it is never given back as not started, whatever
# the caller asked, so no shutdown, cancel or failed hand-off can leave a connector with no lease, no pending and no marker while its
# run begins (a peer would then start it again).
_FINISH_LUA = _LUA_PRELUDE + """
local ptok, pstamp = parse(redis.call('GET', KEYS[2]))
local mine = ptok == ARGV[1]
local started = ARGV[2] == '1'
if not started and redis.call('EXISTS', KEYS[5]) == 1 then started = true end
if started then
    local stamp = tonumber(ARGV[4])
    if (not stamp or stamp <= 0) and mine then stamp = tonumber(pstamp) end
    if not stamp or stamp <= 0 then stamp = now_ms() end
    local cur = redis.call('GET', KEYS[3])
    if cur and tonumber(cur) >= stamp then redis.call('PEXPIRE', KEYS[3], ARGV[3])
    else redis.call('SET', KEYS[3], fmt(stamp), 'PX', ARGV[3]) end
end
if mine then
    redis.call('DEL', KEYS[2])
    if not started then redis.call('SREM', KEYS[4], ARGV[1]) end
end
if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('DEL', KEYS[1]) end
if mine then return 1 end
return 0
"""
# KEYS: lease, pending. ARGV: token, lease ms. Returns {renewed, store time}.
_RENEW_LUA = _LUA_PRELUDE + """
local t = now_ms()
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return {0, fmt(t)} end
redis.call('PEXPIRE', KEYS[1], ARGV[2])
local ptok, pstamp = parse(redis.call('GET', KEYS[2]))
if ptok == ARGV[1] then redis.call('SET', KEYS[2], ptok .. ':' .. pstamp .. ':' .. fmt(t), 'KEEPTTL') end
return {1, fmt(t)}
"""
# KEYS: licences, spent. ARGV: token, ttl ms. A licence is spent once; asking again for one this very event already spent (its
# reply was lost, the event was redelivered) is answered valid again, so a redelivery reaches the row's fence (``begin_licence``), which says whether the first delivery began the run.
_REDEEM_LUA = """
if redis.call('SREM', KEYS[1], ARGV[1]) == 1 then
    redis.call('SET', KEYS[2], '1', 'PX', ARGV[2])
    return 1
end
if redis.call('EXISTS', KEYS[2]) == 1 then return 1 end
return 0
"""


def _s(x: Any) -> str:  # noqa: ANN401
    return x.decode() if isinstance(x, bytes) else str(x)


# --- the store ------------------------------------------------------------------------------------------------------------


class ResumeClaimStore:
    """The claim operations over a store, one shared client. This base holds what both stores share: the breaker (three
    failures in a row shut it, a probe finds when it answers again), the lanes and the offset between this pod's clock and the
    store's. Every call either answers or raises ``StoreUnavailable``; nothing in here gives up on the store."""

    kind = "redis"

    def __init__(self, logger: logging.Logger, *, renew_calls: int, work_calls: int, shared_lane: bool = False) -> None:
        self.logger = logger
        self.lease_seconds = _seconds("CONNECTOR_RESUME_LEASE_SECONDS", DEFAULT_LEASE_SECONDS, logger)
        self.wait_max_seconds = _seconds("CONNECTOR_RESUME_WAIT_MAX_SECONDS", DEFAULT_WAIT_MAX_SECONDS, logger)
        configured_window = _seconds("CONNECTOR_RESUME_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS, logger)
        # A waiter that polls late must not find the marker already gone: the window covers the longest wait and a lease.
        self.window_seconds = max(configured_window, self.wait_max_seconds + self.lease_seconds)
        self.grace_seconds = _seconds("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", TAKEOVER_GRACE_SECONDS, logger)
        self.call_timeout = _REDIS_CALL_BACKSTOP_SECONDS
        self._work_lane = PrioLane(work_calls if not shared_lane else renew_calls + work_calls)
        self._renew_lane = self._work_lane if shared_lane else PrioLane(renew_calls)
        self.clock_offset_ms = 0
        self.boot_ms = 0  # the store's time when it was opened: "a run started after this boot" is read against it
        self.last_answer = _loop_time()
        self.recovered_at = 0.0  # when a shut store last answered again: a waiter's deadline is re-based on it
        self._errors = 0
        self._mark = 0.0
        self._shut = False
        self._recovered: asyncio.Event | None = None
        self._probe_task: asyncio.Task | None = None
        self.closed = False

    # -- breaker ---------------------------------------------------------------------------------------------------------
    @property
    def tripped(self) -> bool:
        return self._shut

    def _ok(self) -> None:
        self._errors = 0
        self._mark = self.last_answer = _loop_time()

    def _is_busy(self, e: Exception) -> bool:
        """The call was turned away because this process (or a peer) asked for too much at once, not because the store is
        failing."""
        return False

    def _fail(self, op: str, e: Exception, started: float) -> None:
        if started < self._mark:
            return  # in flight when an earlier call already counted: the same event
        self._mark = _loop_time()
        self._errors += 1
        if not self._shut:
            self.logger.warning("Boot resume claim store call %s failed (%d in a row): %s", op, self._errors, type(e).__name__)
        if self._errors >= _TRIP_AFTER and not self._shut:
            self._shut = True
            self._recovered = asyncio.Event()
            from app.connectors.core.sync import resume_claim as me

            me.STATUS.store_shut_since = me.STATUS.store_shut_since or _loop_time()
            self.logger.warning("Boot resume claim store is shut after %d failures; the connectors that wait are parked", self._errors)
            if self._probe_task is None or self._probe_task.done():
                self._probe_task = _spawn(self._probe_loop(), "resume_claim_probe", self.logger)

    async def _probe_once(self) -> bool:  # pragma: no cover - overridden
        raise NotImplementedError

    async def _probe_loop(self) -> None:
        event = self._recovered
        assert event is not None
        while not self.closed:
            await asyncio.sleep(_PROBE_EVERY_SECONDS)
            try:
                answered = await asyncio.wait_for(self._probe_once(), self.call_timeout)
            except (TimeoutError, Exception):
                answered = False
            if answered:
                self._errors = 0
                self._mark = self.last_answer = _loop_time()
                self._shut = False
                self.recovered_at = _loop_time()
                from app.connectors.core.sync import resume_claim as me

                me.STATUS.store_shut_since = None
                self.logger.warning("Boot resume claim store answers again; the connectors that waited carry on")
                event.set()
                return

    async def wait_open(self) -> None:
        """Park while the store is shut (cancellable; holds nothing)."""
        while self._shut and not self.closed:
            event = self._recovered
            if event is None:
                return
            await event.wait()

    async def _guarded(self, op: str, prio: int, fn: Callable[[], Awaitable[Any]], *, renew: bool = False) -> Any:  # noqa: ANN401
        if self._shut or self.closed:
            raise StoreUnavailable(shut=True)
        lane = self._renew_lane if renew else self._work_lane
        async with lane.slot(prio):
            if self._shut or self.closed:
                raise StoreUnavailable(shut=True)  # queued behind a lane when the store was shut: fail at once, uncounted
            started = _loop_time()
            sent_ms = time.time() * 1000
            try:
                result = await asyncio.wait_for(fn(), self.call_timeout)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if self._is_busy(e):
                    raise StoreUnavailable(busy=True) from e
                self._fail(op, e, started)
                raise StoreUnavailable from e
        self._ok()
        self._sent_ms, self._recv_ms = sent_ms, time.time() * 1000
        return result

    def now_ms(self) -> int:
        """The store's clock now, as this process last measured it against its own."""
        return int(time.time() * 1000) + self.clock_offset_ms

    def _observe(self, store_ms: int) -> None:
        """The store's clock against ours, measured at the middle of the exchange."""
        mid = (getattr(self, "_sent_ms", None) or time.time() * 1000)
        recv = time.time() * 1000
        self.clock_offset_ms = int(store_ms - (mid + recv) / 2)
        STATUS.note_clock_skew(self.clock_offset_ms, self.logger if isinstance(getattr(self, "logger", None), logging.Logger) else None)

    # -- operations (store clock only) -------------------------------------------------------------------------------------
    async def open_check(self) -> int:
        """The store's time in ms (also the health check, and this pod's boot reference)."""
        raise NotImplementedError

    async def claim(self, connector_id: str, token: str, owed: int) -> ClaimResult:
        raise NotImplementedError

    async def adopt(self, connector_id: str, old: str, new: str, owed: int) -> tuple[str, int]:
        """("adopted", stamp) | ("redeemed", 0): the old licence was already spent, nothing starts | ("none", 0)."""
        raise NotImplementedError

    async def confirm(self, connector_id: str, old: str) -> bool:
        raise NotImplementedError

    async def finish(self, connector_id: str, token: str, *, started: bool, stamp: int) -> bool:
        raise NotImplementedError

    async def renew_many(self, items: list[tuple[str, str]]) -> dict[str, bool]:
        raise NotImplementedError

    async def redeem(self, connector_id: str, token: str) -> bool:
        raise NotImplementedError

    async def _closer(self) -> None:
        return None

    async def close(self, *, release: bool = True) -> None:
        self.closed = True
        if self._recovered is not None:
            self._recovered.set()
        if self._probe_task is not None:
            self._probe_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._probe_task
        if _p().active is self:
            set_active_store(None)
        if release:
            with contextlib.suppress(Exception):
                await self._closer()

    # -- opening -----------------------------------------------------------------------------------------------------------
    @classmethod
    async def open(cls, logger: logging.Logger, redis_config: RedisConfig) -> ResumeClaimStore | None:
        """The store, None when this mode needs none, and ``StoreUnavailable`` when it cannot be reached (the caller waits
        for it: nothing resumes unclaimed while a store is configured and down)."""
        from app.services.redis.config import ClientOptions, RedisConnectionConfig
        from app.services.redis.connection_provider_factory import (
            default_redis_mode,
            get_prepared_redis_provider,
            uses_pg_state,
        )

        try:
            if default_redis_mode() == "inprocess":
                return None  # one process: nothing to exclude
            if uses_pg_state():
                store: ResumeClaimStore = await PgResumeClaimStore.create(logger)
            else:
                provider = await get_prepared_redis_provider(RedisConnectionConfig.from_redis_config(redis_config))
                client = provider.create_client(
                    ClientOptions(
                        decode_responses=True,
                        max_connections=_REDIS_RENEW_CALLS + _REDIS_WORK_CALLS + 4,
                        socket_timeout_seconds=_CALL_SECONDS,
                        socket_connect_timeout_seconds=_CALL_SECONDS,
                        retry_attempts=0,
                    )
                )
                store = RedisResumeClaimStore(logger, client, provider.key_namespace or "", closer=client.aclose)
            try:
                store.boot_ms = boot_reference_ms(
                    await asyncio.wait_for(
                        store.open_check(), _PG_HEALTH_CHECK_SECONDS if store.kind == "postgres" else _HEALTH_CHECK_SECONDS
                    )
                )
            except BaseException:
                # The pool of this configuration is shared by the next attempt: it is kept, not closed under it.
                await store.close(release=store.kind != "postgres")
                raise
        except asyncio.CancelledError:
            raise
        except Exception as e:
            from app.core.db.errors import DbConfigError

            # A configuration error says what is wrong (its text names no value); any other error is the store's own text.
            now = time.monotonic()
            if now - _OPEN_WARNED[0] >= _OPEN_WARN_EVERY_SECONDS:  # the retry asks every 5 s: one line, then one every few minutes
                _OPEN_WARNED[0] = now
                logger.warning(
                    "Boot resume claim store cannot be opened (%s)", str(e) if isinstance(e, DbConfigError) else type(e).__name__
                )
            raise StoreUnavailable from e
        set_active_store(store)
        return store


class RedisResumeClaimStore(ResumeClaimStore):
    def __init__(self, logger: logging.Logger, client: Any, namespace: str, closer: Callable[[], Awaitable[None]] | None = None) -> None:  # noqa: ANN401
        super().__init__(logger, renew_calls=_REDIS_RENEW_CALLS, work_calls=_REDIS_WORK_CALLS)
        self._client = client
        self._ns = f"{namespace}:" if namespace else ""
        self._close_client = closer
        (
            self._claim_script, self._adopt_script, self._confirm_script, self._finish_script, self._renew_script, self._redeem_script,
        ) = (client.register_script(lua) for lua in (_CLAIM_LUA, _ADOPT_LUA, _CONFIRM_LUA, _FINISH_LUA, _RENEW_LUA, _REDEEM_LUA))

    async def _closer(self) -> None:
        if self._close_client is not None:
            await self._close_client()

    def _keys(self, connector_id: str) -> list[str]:
        # The connector id is a hash tag: every key of a connector shares a slot on Cluster and MemoryDB.
        tag = f"{self._ns}pipeshub:resume:{{{connector_id}}}"
        return [f"{tag}:lease", f"{tag}:pending", f"{tag}:done", f"{tag}:lic"]

    def _is_busy(self, e: Exception) -> bool:
        return "No connection available" in str(e)

    @property
    def _ttl_ms(self) -> int:
        return (self.window_seconds + self.grace_seconds + self.lease_seconds) * 1000

    async def _probe_once(self) -> bool:
        try:
            await self._client.set(f"{self._ns}pipeshub:resume:{{probe}}", "1", px=2000)
            return True
        except Exception:
            return False

    async def open_check(self) -> int:
        await self._client.ping()
        await self._client.set(f"{self._ns}pipeshub:resume:{{probe}}", "1", px=2000)  # a write: READONLY is not open
        sec, usec = await self._client.time()
        ms = int(sec) * 1000 + int(usec) // 1000
        self._sent_ms = time.time() * 1000
        self._observe(ms)
        return ms

    async def claim(self, connector_id: str, token: str, owed: int) -> ClaimResult:
        keys = self._keys(connector_id)
        out = await self._guarded(
            "claim", PRIO_CLAIM,
            lambda: self._claim_script(keys=keys, args=[token, self.lease_seconds * 1000, owed, self.grace_seconds * 1000, self._ttl_ms]),
        )
        kind, stamp, old, now = _s(out[0]), int(_s(out[1])), _s(out[2]), int(_s(out[3]))
        self._observe(now)
        return ClaimResult(kind, stamp, old)

    async def adopt(self, connector_id: str, old: str, new: str, owed: int) -> tuple[str, int]:
        keys = self._keys(connector_id)
        out = await self._guarded(
            "adopt", PRIO_FINISH,
            lambda: self._adopt_script(keys=keys, args=[old, new, self.lease_seconds * 1000, owed, self._ttl_ms]),
        )
        self._observe(int(_s(out[2])))
        return _s(out[0]), int(_s(out[1]))

    async def confirm(self, connector_id: str, old: str) -> bool:
        keys = self._keys(connector_id)
        out = await self._guarded(
            "confirm", PRIO_FINISH, lambda: self._confirm_script(keys=keys[:3], args=[old, self.window_seconds * 1000])
        )
        return bool(int(_s(out)))

    async def finish(self, connector_id: str, token: str, *, started: bool, stamp: int) -> bool:
        keys = self._keys(connector_id)
        keys = [*keys, keys[3].removesuffix(":lic") + f":spent:{token}"]
        out = await self._guarded(
            "finish", PRIO_FINISH,
            lambda: self._finish_script(keys=keys, args=[token, int(started), self.window_seconds * 1000, stamp]),
        )
        return bool(int(_s(out)))

    async def renew_many(self, items: list[tuple[str, str]]) -> dict[str, bool]:
        async def one(cid: str, token: str) -> tuple[str, bool]:
            keys = self._keys(cid)
            out = await self._guarded(
                "renew", PRIO_RENEW,
                lambda: self._renew_script(keys=keys[:2], args=[token, self.lease_seconds * 1000]),
                renew=True,
            )
            self._observe(int(_s(out[1])))
            return cid, bool(int(_s(out[0])))

        results = await asyncio.gather(*[one(c, t) for c, t in items], return_exceptions=True)
        out: dict[str, bool] = {}
        for r in results:
            if isinstance(r, asyncio.CancelledError):
                raise r
            if isinstance(r, tuple):
                out[r[0]] = r[1]
        if not out and items:
            raise StoreUnavailable
        return out

    async def redeem(self, connector_id: str, token: str) -> bool:
        keys = self._keys(connector_id)
        spent = keys[3].removesuffix(":lic") + f":spent:{token}"
        out = await self._guarded(
            "redeem", PRIO_FINISH, lambda: self._redeem_script(keys=[keys[3], spent], args=[token, self._ttl_ms])
        )
        return bool(int(_s(out)))


# --- PostgreSQL -----------------------------------------------------------------------------------------------------------

_KV = "platform.kv_entries"
_PG_READ = """/* pipeshub:resume.read */
SELECT
  (SELECT convert_from(value, 'UTF8') FROM platform.kv_entries WHERE key = $1 AND expires_at > clock_timestamp()) AS done,
  (SELECT convert_from(value, 'UTF8') FROM platform.kv_entries WHERE key = $2 AND expires_at > clock_timestamp()) AS pending,
  (SELECT (extract(epoch FROM clock_timestamp() - updated_at) * 1000)::bigint
     FROM platform.kv_entries WHERE key = $2 AND expires_at > clock_timestamp()) AS pending_age_ms,
  (SELECT convert_from(value, 'UTF8') FROM platform.kv_entries WHERE key = $3 AND expires_at > clock_timestamp()) AS lease,
  (extract(epoch FROM clock_timestamp()) * 1000)::bigint AS now_ms"""
_PG_ACQUIRE = """/* pipeshub:resume.acquire */
INSERT INTO platform.kv_entries (key, value, expires_at, updated_at)
VALUES ($1, convert_to($2, 'UTF8'), clock_timestamp() + make_interval(secs => $3::double precision), clock_timestamp())
ON CONFLICT (key) DO UPDATE SET value = excluded.value, expires_at = excluded.expires_at, updated_at = clock_timestamp()
WHERE platform.kv_entries.expires_at <= clock_timestamp() OR platform.kv_entries.value = excluded.value
RETURNING true"""
_PG_PUT = """/* pipeshub:resume.put */
INSERT INTO platform.kv_entries (key, value, expires_at, updated_at)
SELECT u.k, convert_to(u.v, 'UTF8'), clock_timestamp() + make_interval(secs => u.s), clock_timestamp()
FROM unnest($1::text[], $2::text[], $3::double precision[]) AS u(k, v, s)
ON CONFLICT (key) DO UPDATE SET value = excluded.value, expires_at = excluded.expires_at, updated_at = clock_timestamp()"""
_PG_DROP = """/* pipeshub:resume.drop */
DELETE FROM platform.kv_entries WHERE key = ANY($1::text[])"""
_PG_DROP_IF = """/* pipeshub:resume.dropif */
DELETE FROM platform.kv_entries WHERE key = $1 AND value = convert_to($2, 'UTF8')"""
_PG_TAKE = """/* pipeshub:resume.take */
DELETE FROM platform.kv_entries WHERE key = $1 AND expires_at > clock_timestamp() RETURNING true"""
_PG_LIVE = """/* pipeshub:resume.live */
SELECT true FROM platform.kv_entries WHERE key = $1 AND expires_at > clock_timestamp()"""
_PG_RENEW = """/* pipeshub:resume.renew */
UPDATE platform.kv_entries e SET expires_at = clock_timestamp() + make_interval(secs => $3::double precision), updated_at = clock_timestamp()
FROM unnest($1::text[], $2::text[]) AS u(k, tok)
WHERE e.key = u.k AND e.value = convert_to(u.tok, 'UTF8') AND e.expires_at > clock_timestamp()
RETURNING e.key"""
_PG_TOUCH = """/* pipeshub:resume.touch */
UPDATE platform.kv_entries e SET updated_at = clock_timestamp()
FROM unnest($1::text[], $2::text[]) AS u(k, prefix)
WHERE e.key = u.k AND e.expires_at > clock_timestamp() AND convert_from(e.value, 'UTF8') LIKE u.prefix || '%'"""
_PG_CLOCK = """/* pipeshub:resume.clock */
SELECT (extract(epoch FROM clock_timestamp()) * 1000)::bigint"""


class _PgDb:
    """The claim's own pool (``CLAIM_PG_POOL`` connections, its own configuration so ``RuntimeDb`` gives it a pool of its own
    and the consumers can never wait behind it)."""

    def __init__(self, runtime: Any) -> None:  # noqa: ANN401
        self.rt = runtime

    @contextlib.asynccontextmanager
    async def tx(self, lock: str | None = None, lock_timeout_ms: int | None = None) -> AsyncIterator[Any]:
        from app.services.pg_state import _LOCK_TIMEOUT, _POOL_LOCK

        uow = (await self.rt.db()).runtime_uow(write=True)
        async with uow as tx:
            if lock is not None:
                if lock_timeout_ms is not None:
                    await tx.fetchval(_LOCK_TIMEOUT, str(int(lock_timeout_ms)))
                await tx.fetchval(_POOL_LOCK, lock)
            yield tx

    async def close(self) -> None:
        db = await self.rt.db()
        await db.close()


class PgResumeClaimStore(ResumeClaimStore):
    """The same operations on PostgreSQL state (``REDIS_MODE=postgres``): each claim, adopt, confirm and finish is one
    transaction under the connector's advisory lock; a batch of renews is one statement."""

    kind = "postgres"

    def __init__(self, logger: logging.Logger, db: Any, pool: int = CLAIM_PG_POOL) -> None:  # noqa: ANN401
        # pool >= 3: one connection renews, the rest claim and finish (finish first). Fewer: one lane, finish and renew first.
        super().__init__(
            logger,
            renew_calls=1 if pool >= 3 else max(1, pool),
            work_calls=pool - 1 if pool >= 3 else 0,
            shared_lane=pool < 3,
        )
        self.call_timeout = _PG_CALL_SECONDS
        self._db = db
        self.pool = pool

    @classmethod
    async def create(cls, logger: logging.Logger) -> PgResumeClaimStore:
        import dataclasses

        from app.services.pg_runtime import RuntimeDb, runtime_db_config

        raw = os.getenv("CONNECTOR_RESUME_PG_POOL")
        try:
            pool = max(1, int(raw)) if raw else CLAIM_PG_POOL
        except ValueError:
            pool = CLAIM_PG_POOL
        cfg = dataclasses.replace(runtime_db_config(), pool_max=pool, pool_min=1)
        return cls(logger, _PgDb(RuntimeDb(cfg)), pool)

    async def _closer(self) -> None:
        await self._db.close()

    def _is_busy(self, e: Exception) -> bool:
        """A wait for the connector's advisory lock that ran out: a peer's claim of the same connector is still in its
        transaction (on a slow server that takes seconds). Contention, not a failing store."""
        from app.core.db.errors import LockTimeout

        return isinstance(e, LockTimeout)

    @staticmethod
    def _k(connector_id: str) -> tuple[str, str, str, str]:
        base = f"state:resume2:{connector_id}"
        return f"{base}:lease", f"{base}:pending", f"{base}:done", f"{base}:lic:"

    @contextlib.asynccontextmanager
    async def _locked(self, connector_id: str) -> AsyncIterator[Any]:
        from app.utils.db_query_log import expecting

        with expecting("55P03"):
            async with self._db.tx(lock=f"resume2:{connector_id}", lock_timeout_ms=int(_CALL_SECONDS * 1000)) as tx:
                yield tx

    @property
    def _ttl(self) -> float:
        return float(self.window_seconds + self.grace_seconds + self.lease_seconds)

    async def _probe_once(self) -> bool:
        try:
            async with self._db.tx() as tx:
                await tx.execute(_PG_PUT, ["state:resume2:probe"], ["1"], [2.0])
            return True
        except Exception:
            return False

    async def open_check(self) -> int:
        async with self._db.tx() as tx:
            await tx.execute(_PG_PUT, ["state:resume2:probe"], ["1"], [2.0])  # a write: a read-only server is not open
            ms = int(await tx.fetchval(_PG_CLOCK))
        self._sent_ms = time.time() * 1000
        self._observe(ms)
        return ms

    @staticmethod
    def _split(pending: str | None) -> tuple[str, int]:
        tok, _, stamp = (pending or "").partition(":")
        return tok, int(stamp or 0)

    async def claim(self, connector_id: str, token: str, owed: int) -> ClaimResult:
        lease_k, pend_k, done_k, lic_p = self._k(connector_id)

        async def run() -> ClaimResult:
            async with self._locked(connector_id) as tx:
                row = await tx.fetchrow(_PG_READ, done_k, pend_k, lease_k)
                now = int(row["now_ms"])
                self._seen = now
                if row["done"] is not None and owed <= int(row["done"]):
                    return ClaimResult("done")
                if row["pending"] is not None:
                    ptok, pstamp = self._split(row["pending"])
                    if ptok == token and row["lease"] == token:
                        await tx.fetchval(_PG_ACQUIRE, lease_k, token, float(self.lease_seconds))
                        await tx.execute(_PG_TOUCH, [pend_k], [token + ":"])
                        return ClaimResult("acquired", pstamp)
                    if row["lease"] is not None:
                        return ClaimResult("held")
                    if int(row["pending_age_ms"]) > (self.lease_seconds + self.grace_seconds) * 1000:
                        return ClaimResult("lapsed", pstamp, ptok)
                    return ClaimResult("held")
                if row["lease"] is not None:
                    return ClaimResult("held")
                if not await tx.fetchval(_PG_ACQUIRE, lease_k, token, float(self.lease_seconds)):
                    return ClaimResult("held")
                stamp = owed if 0 < owed < OWED_ALWAYS else now
                await tx.execute(
                    _PG_PUT, [pend_k, lic_p + token], [f"{token}:{stamp}", "1"], [self._ttl, self._ttl]
                )
                return ClaimResult("acquired", stamp)

        out = await self._guarded("claim", PRIO_CLAIM, run)
        self._observe(self._seen)
        return out

    async def adopt(self, connector_id: str, old: str, new: str, owed: int) -> tuple[str, int]:
        lease_k, pend_k, done_k, lic_p = self._k(connector_id)

        async def run() -> tuple[str, int]:
            async with self._locked(connector_id) as tx:
                row = await tx.fetchrow(_PG_READ, done_k, pend_k, lease_k)
                self._seen = int(row["now_ms"])
                ptok, pstamp = self._split(row["pending"])
                if row["pending"] is None:
                    return "none", 0
                if ptok == new:
                    await tx.fetchval(_PG_ACQUIRE, lease_k, new, float(self.lease_seconds))
                    return "adopted", pstamp
                if ptok != old or row["lease"] is not None:
                    return "none", 0
                # Taking the old licence out and finding it there is one statement: a consumer's redeem is either before
                # it (the start is made: confirm) or after it (its event is dropped).
                had = await tx.fetchval(_PG_TAKE, lic_p + old)
                if not had and owed != OWED_ALWAYS:
                    return "redeemed", 0
                stamp = owed if 0 < owed < OWED_ALWAYS else self._seen
                await tx.fetchval(_PG_ACQUIRE, lease_k, new, float(self.lease_seconds))
                await tx.execute(_PG_PUT, [pend_k, lic_p + new], [f"{new}:{stamp}", "1"], [self._ttl, self._ttl])
                return "adopted", stamp

        out = await self._guarded("adopt", PRIO_FINISH, run)
        self._observe(self._seen)
        return out

    async def confirm(self, connector_id: str, old: str) -> bool:
        lease_k, pend_k, done_k, _ = self._k(connector_id)

        async def run() -> bool:
            async with self._locked(connector_id) as tx:
                row = await tx.fetchrow(_PG_READ, done_k, pend_k, lease_k)
                ptok, pstamp = self._split(row["pending"])
                if row["pending"] is None or ptok != old:
                    return False
                cur = int(row["done"]) if row["done"] is not None else 0
                await tx.execute(_PG_PUT, [done_k], [str(max(cur, pstamp))], [float(self.window_seconds)])
                # The lease row first, then the pending row: the order the renew batch and the claim take them in (a renew that took
                # them the other way round deadlocked with a finish).
                await tx.execute(_PG_DROP_IF, lease_k, old)
                await tx.execute(_PG_DROP, [pend_k])
                return True

        return bool(await self._guarded("confirm", PRIO_FINISH, run))

    async def finish(self, connector_id: str, token: str, *, started: bool, stamp: int) -> bool:
        lease_k, pend_k, done_k, lic_p = self._k(connector_id)

        async def run() -> bool:
            async with self._locked(connector_id) as tx:
                row = await tx.fetchrow(_PG_READ, done_k, pend_k, lease_k)
                ptok, pstamp = self._split(row["pending"])
                mine = row["pending"] is not None and ptok == token
                begun = started
                if not begun and mine:
                    # Taking the licence row out and finding it there is one statement, as in ``adopt``: a redeem that has deleted it
                    # but not yet committed holds its row lock, so this DELETE waits for it and then finds nothing. A plain read of
                    # the spent row would miss that redeem and give a licence back that its consumer is about to start.
                    begun = not await tx.fetchval(_PG_TAKE, lic_p + token)  # no licence row: redeemed, a start made or in flight
                if not begun and await tx.fetchval(_PG_LIVE, lease_k.removesuffix(":lease") + f":spent:{token}"):
                    begun = True  # a redeemed licence is a start made or in flight: never given back as not started
                if begun:
                    cur = int(row["done"]) if row["done"] is not None else 0
                    at = stamp if stamp > 0 else (pstamp if mine and pstamp > 0 else int(row["now_ms"]))
                    await tx.execute(_PG_PUT, [done_k], [str(max(cur, at))], [float(self.window_seconds)])
                # The lease row first, then the pending row (see ``confirm``).
                await tx.execute(_PG_DROP_IF, lease_k, token)
                if mine:
                    await tx.execute(_PG_DROP, [pend_k])
                return mine

        return bool(await self._guarded("finish", PRIO_FINISH, run))

    async def renew_many(self, items: list[tuple[str, str]]) -> dict[str, bool]:
        if not items:
            return {}
        leases = [self._k(c)[0] for c, _ in items]
        pends = [self._k(c)[1] for c, _ in items]
        toks = [t for _, t in items]

        async def run() -> tuple[set[str], int]:
            async with self._db.tx() as tx:
                rows = await tx.fetch(_PG_RENEW, leases, toks, float(self.lease_seconds))
                await tx.execute(_PG_TOUCH, pends, [t + ":" for t in toks])
                now = int(await tx.fetchval(_PG_CLOCK))
            return {r["key"] for r in rows}, now

        renewed, now = await self._guarded("renew", PRIO_RENEW, run, renew=True)
        self._observe(now)
        return {c: lease in renewed for (c, _), lease in zip(items, leases, strict=True)}

    async def redeem(self, connector_id: str, token: str) -> bool:
        lic = self._k(connector_id)[3] + token

        spent = self._k(connector_id)[0].removesuffix(":lease") + f":spent:{token}"

        async def run() -> bool:
            async with self._db.tx() as tx:
                if await tx.fetchval(_PG_TAKE, lic):
                    await tx.execute(_PG_PUT, [spent], ["1"], [self._ttl])
                    return True
                return bool(await tx.fetchval(_PG_LIVE, spent))  # a redelivery of an event that already spent it

        return bool(await self._guarded("redeem", PRIO_FINISH, run))


# --- the protocol -----------------------------------------------------------------------------------------------------------


@dataclass
class ResumeJob:
    """What the protocol needs to know of one connector, and the three things it may ask the caller to do."""

    connector_id: str
    owed: int  # 0 nothing owed, a stamp (ms): interrupted then, OWED_ALWAYS
    read_row: Callable[[], Awaitable[RowView]]
    publish: Callable[[str], Awaitable[StartOutcome]]  # hand the start to the consumers, carrying the licence token
    queue_failed: Callable[[], Awaitable[None]]  # a start that failed after the licence: queue it for the drain
    #: Record the catch-up a live run owes on its row (``owe_catch_up_on_live_run``, on the row as it is now). True: recorded (or the
    #: connector is gone); False: the row is no longer a running row (the run ended, or changed): decide again. None (a job built with
    #: no way to record it): the live run is taken as the catch-up, as a run in flight always was for a connector owed nothing more.
    owe_catch_up: Callable[[], Awaitable[bool]] | None = None
    #: When the catch-up last could not be recorded because the graph failed (the loop's clock); None once it was decided.
    graph_failed_at: float | None = None


@dataclass
class _Holder:
    connector_id: str
    token: str
    stamp: int = 0
    started: bool = False  # the publish returned and the start counts: whatever else happens, the licence is never given back unstarted
    lost: bool = False
    done: bool = False


class ResumeClaim:
    """The per-connector protocol over a store."""

    def __init__(self, logger: logging.Logger, store: ResumeClaimStore) -> None:
        self.logger = logger
        self.store = store
        self._admit = asyncio.Semaphore(_MAX_CONNECTORS_IN_FLIGHT)
        self._holders: dict[str, _Holder] = {}
        self._tasks: set[asyncio.Task] = set()
        self._renewer: asyncio.Task | None = None
        self._closing = False

    # -- asking ---------------------------------------------------------------------------------------------------------------
    async def _ask(self, op: Callable[[], Awaitable[Any]]) -> Any:  # noqa: ANN401
        """Ask until the store answers, parked while it is shut (holding nothing but this connector's own slot)."""
        attempt = 0
        while True:
            await self.store.wait_open()
            try:
                return await op()
            except StoreUnavailable as e:
                if self._closing:
                    raise
                if e.shut:
                    continue
                await asyncio.sleep(_ASK_PAUSES[min(attempt, len(_ASK_PAUSES) - 1)])
                attempt += 1

    # -- holding a licence ------------------------------------------------------------------------------------------------------
    def _register(self, connector_id: str, token: str, stamp: int = 0) -> _Holder:
        holder = _Holder(connector_id, token, stamp)
        self._holders[connector_id] = holder
        if self._renewer is None or self._renewer.done():
            self._renewer = _spawn(self._renew_loop(), "resume_renew", self.logger)
        return holder

    def _unregister(self, holder: _Holder) -> None:
        holder.done = True
        if self._holders.get(holder.connector_id) is holder:
            del self._holders[holder.connector_id]

    async def _renew_loop(self) -> None:
        interval = max(1.0, self.store.lease_seconds / 4)
        while self._holders:
            await asyncio.sleep(interval)
            items = [(h.connector_id, h.token) for h in self._holders.values() if not h.done]
            if not items:
                continue
            try:
                answers = await self.store.renew_many(items)
            except StoreUnavailable:
                continue  # the store could not say: the lease may lapse, and a start's licence is checked by the consumer
            for cid, ok in answers.items():
                holder = self._holders.get(cid)
                if holder is not None and not ok and not holder.done:
                    holder.lost = True
                    self.logger.warning("Boot resume lease for %s was lost", cid)

    def _finish_in_background(self, holder: _Holder, stamp: int, *, started: bool) -> None:
        """Written until answered, off the critical path. A finish that is never answered leaves the licence pending, which a
        peer recovers by the takeover rule."""

        async def go() -> None:
            try:
                await self._ask(lambda: self.store.finish(holder.connector_id, holder.token, started=started, stamp=stamp))
            except (StoreUnavailable, asyncio.CancelledError):
                pass
            finally:
                self._unregister(holder)

        task = _spawn(go(), f"resume_finish_{holder.connector_id}", self.logger)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _give_back_now(self, holder: _Holder, stamp: int, *, started: bool, bound: float = _SHUTDOWN_GIVE_BACK_SECONDS) -> None:
        """At shutdown: one bounded attempt, then what is left is recovered by the takeover rule."""
        from app.core.org_context import spawn_in_request

        with contextlib.suppress(Exception, asyncio.CancelledError):
            finish = spawn_in_request(self.store.finish(holder.connector_id, holder.token, started=started, stamp=stamp))
            # The finish outlives the bound. The store has logged its failure by then: read it, or asyncio reports it as never retrieved.
            finish.add_done_callback(lambda f: f.cancelled() or f.exception())
            await asyncio.wait_for(asyncio.shield(finish), bound)
        self._unregister(holder)

    # -- the decision ---------------------------------------------------------------------------------------------------------
    def _started_ms(self, row: RowView) -> int:
        """The latest the row's start can have been, on the store's clock: as written, or (a pod clock wrote it) that moment on this
        pod's view of the store's clock plus the skew the contract allows. An unknown start therefore covers a connector for a bounded
        time and no longer: a boot later than that sees an old start and resumes."""
        if not row.start_unknown:
            return row.last_started_ms
        return row.last_started_ms + self.store.clock_offset_ms + UNKNOWN_START_SKEW_SECONDS * 1000

    def _start_visible(self, owed: int, stamp: int, row: RowView) -> bool:
        if owed == OWED_ALWAYS:
            if row.status == _STATUS_QUEUED and row.start_unknown:
                return True  # a start on a pod clock says nothing of when: the drain holding the row queued is the start
            if row.status in _STATUS_RUNNING and row.start_unknown:
                return False  # a live run on a pod clock is never its resume's start (``_serves_the_resume``): the debt is recorded
            return self._started_ms(row) > self.store.boot_ms
        return row.last_started_ms >= stamp or row.status in (*_STATUS_RUNNING, _STATUS_QUEUED)

    def _serves_the_resume(self, owed: int, row: RowView) -> bool:
        """A run in flight, or the drain holding the row queued, is this resume's start: a marker is written for it and nothing
        is published. An always-owed connector is not served by a run that began before this boot (a catch-up is owed)."""
        if row.status == _STATUS_QUEUED:
            return True
        # An always-owed connector's run is its resume's start only when it began since this boot; a start on a pod clock says nothing of when, so it
        # is never taken for one (the catch-up is recorded on the live run's row: at worst one sequential run after it). For the other connectors a
        # live run is the start, whatever its stamp.
        if row.status not in _STATUS_RUNNING or (owed == OWED_ALWAYS and (row.start_unknown or row.last_started_ms <= self.store.boot_ms)):
            return False
        # A run is alive while it holds its sync lease, which a killed pod's lapses (the coordinator's word, as the start-up sweep
        # takes it). Where the coordinator cannot say, while its heartbeat moves. A row left SYNCING by a pod that was killed is not
        # a run in flight: it is resumed, as it was before the claim existed, whenever the replacement boots (the repair that would
        # mark it failed runs after 30-35 minutes; waiting for it would leave the connector idle that long).
        return self._run_alive(row)

    def _run_alive(self, row: RowView) -> bool:
        """Whether the run a running row shows is alive: its sync lease (the coordinator's word), or where the coordinator cannot say, its
        heartbeat."""
        if row.leased is not None:
            return row.leased
        from app.connectors.core.sync.sync_runner import stale_sync_after_ms

        if row.heartbeat_pod:
            # A heartbeat written from a pod clock cannot be compared with the store's: the run is alive (never begin a licence on it) until a
            # reader's own note of this value, on the store's clock, is a whole stale window old and the value has not moved.
            return not heartbeat_observed_dead(row.updated_ms, row.hb_seen_value, row.hb_seen_at_ms, self.store.now_ms(), stale_sync_after_ms())
        return row.updated_ms > self.store.now_ms() - stale_sync_after_ms()

    async def resume_one(self, job: ResumeJob) -> bool:
        """Phase B for one connector, from its claim to its start or hand-back. True: wait behind a holder (a waiter)."""
        async with self._admit:
            return await self._claim_and_go(job)

    async def _claim_and_go(self, job: ResumeJob) -> bool:
        token = uuid.uuid4().hex
        res = await self._ask(lambda: self.store.claim(job.connector_id, token, job.owed))
        return await self._after_claim(job, token, res)

    async def _after_claim(self, job: ResumeJob, token: str, res: ClaimResult) -> bool:
        cid = job.connector_id
        if res.kind == "done":
            return False
        if res.kind == "held":
            return True
        if res.kind == "lapsed":
            row = await job.read_row()
            if self._start_visible(job.owed, res.stamp, row):
                await self._ask(lambda: self.store.confirm(cid, res.token))
                STATUS.taken_over += 1
                return False
            kind, stamp = await self._ask(lambda: self.store.adopt(cid, res.token, token, job.owed))
            if kind == "redeemed":
                await self._ask(lambda: self.store.confirm(cid, res.token))
                return False
            if kind == "none":
                return True
            platform_events.emit("connector.boot_resume.taken_over")
            self.logger.warning("Boot resume of %s taken over from a holder that did not start it", cid)
            return await self._hold(job, token, stamp)
        return await self._hold(job, token, res.stamp)

    async def _hold(self, job: ResumeJob, token: str, stamp: int) -> bool:
        """This pod holds the licence: re-read the row, then start (publish), or hand the licence back. True: wait."""
        holder = self._register(job.connector_id, token, stamp)
        settled = False
        outcome: StartOutcome | None = None
        try:
            row = await job.read_row()
            if row.status == ROW_GONE:
                self._finish_in_background(holder, stamp, started=False)
                settled = True
                return False
            if self._serves_the_resume(job.owed, row):
                # The drain owns it, or a run is in flight: that is its start. A marker, and no publish.
                self._finish_in_background(holder, stamp, started=True)
                settled = True
                return False
            if job.owed == OWED_ALWAYS and row.status in _STATUS_RUNNING and self._run_alive(row):
                # An always-owed connector's run that began before this boot is alive: it is not this resume's start (a catch-up is
                # owed), and no event may be published behind it (a consumer in another process cannot see it). The catch-up is
                # recorded on the row, and the run's own finish runs the connector once more (a run that dies leaves the flag for
                # the stale repair and the next boot).
                try:
                    recorded = True if job.owe_catch_up is None else await job.owe_catch_up()
                    job.graph_failed_at = None
                except Exception as e:  # a graph that cannot be read or written now: decide again, never publish behind the live run
                    error_class.log_failure(
                        self.logger, "resume_claim.owe_catch_up_failed", e, level=logging.WARNING, include_error_text=False, connector_id=job.connector_id
                    )
                    recorded = False
                    job.graph_failed_at = _loop_time()
                if not recorded:
                    self._finish_in_background(holder, stamp, started=False)  # the row moved: ask again from the claim
                    settled = True
                    return True
                holder.started = True
                self._finish_in_background(holder, stamp, started=True)
                settled = True
                return False
            if row.status in _STATUS_RUNNING:
                covered = False  # a run that is not in flight (``_serves_the_resume`` said so) served nothing: it died
            elif 0 < job.owed < OWED_ALWAYS:
                covered = not row.flagged
            elif job.owed == 0:
                # Nothing was interrupted: a run that began since this process booted, or within the marker window, is as good as a
                # resume (a peer that has not reached the row yet leaves no marker for it; resuming a connector that ran minutes ago
                # would only run it twice).
                covered = self._started_ms(row) > min(self.store.boot_ms, self.store.now_ms() - self.store.window_seconds * 1000)
            else:
                covered = self._started_ms(row) > self.store.boot_ms
            if covered:
                # Another run served this interruption (the drain's, a user's, a schedule's): it is this resume's start, so the marker
                # is written and a pod booting later does not run the connector again.
                holder.started = True
                self._finish_in_background(holder, stamp, started=True)
                settled = True
                return False
            if holder.lost:
                self._finish_in_background(holder, stamp, started=False)
                settled = True
                return True
            judged = JUDGED_RUN.set((row.started_raw_ms, row.updated_ms) if row.status in _STATUS_RUNNING else None)
            try:
                outcome = await job.publish(token)
            finally:
                JUDGED_RUN.reset(judged)
            holder.started = outcome.counts_as_resumed
            if outcome.counts_as_resumed:
                self._finish_in_background(holder, stamp, started=True)
            else:
                self._finish_in_background(holder, stamp, started=False)
                if outcome is StartOutcome.FAILED:
                    await job.queue_failed()
            settled = True
            return False
        except BaseException:
            if not settled:
                # A cancel after the publish returned is a start that happened, whatever came after.
                started = outcome is not None and outcome.counts_as_resumed
                await asyncio.shield(self._give_back_now(holder, stamp, started=started))
            raise

    # -- waiting behind a holder -------------------------------------------------------------------------------------------------
    def spawn_waiter(self, job: ResumeJob, hold_task: Callable[[asyncio.Task], None] | None = None) -> asyncio.Task:
        task = _spawn(self.wait_for_takeover(job), f"resume_takeover_{job.connector_id}", self.logger)
        if hold_task is not None:
            hold_task(task)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        STATUS.waiters += 1
        task.add_done_callback(lambda _t: setattr(STATUS, "waiters", STATUS.waiters - 1))
        return task

    async def wait_for_takeover(self, job: ResumeJob) -> bool:
        """Poll behind a holder that may die; resume in its place when its licence lapses with nothing started. Ends when the
        connector is done, or when the wait has run out while the store was answering. The deadline is re-based on the end of
        an outage: a wait never runs out because the store was down, nor because the graph was, with a live run's catch-up still
        to record (nothing else knows of that debt: a wait that ended there would leave it to the next boot)."""
        store = self.store
        loop = asyncio.get_running_loop()
        spawned = loop.time()
        interval = max(1.0, store.lease_seconds / 4)
        while True:
            await asyncio.sleep(interval)
            if (
                not store.tripped
                and loop.time() >= max(
                    spawned + store.wait_max_seconds,
                    max(store.recovered_at, job.graph_failed_at or 0.0) + 2 * store.lease_seconds + 60,
                )
            ):
                self.logger.warning(
                    "Boot resume of %s: gave up waiting behind a holder; this process recorded nothing on the row, the holder or the next boot resumes it",
                    job.connector_id,
                )
                return False
            try:
                async with self._admit:
                    wait = await self._claim_and_go(job)
            except StoreUnavailable:
                return False  # shutting down
            if not wait:
                return True

    # -- shutdown ----------------------------------------------------------------------------------------------------------------
    async def close(self) -> None:
        """Stop the tasks, give each licence back with one bounded attempt, close the store."""
        self._closing = True
        holders = [h for h in self._holders.values() if not h.done]
        tasks = list(self._tasks)
        if self._renewer is not None:
            tasks.append(self._renewer)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # A licence whose publish returned is a start that happened: it is written as started (its finish was cancelled above,
        # unfinished), never given back; the others are given back unstarted.
        await asyncio.gather(*[self._give_back_now(h, h.stamp, started=h.started) for h in holders], return_exceptions=True)
        await self.store.close()
