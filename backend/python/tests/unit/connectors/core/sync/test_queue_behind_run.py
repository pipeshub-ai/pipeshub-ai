"""A request that cannot start now (the concurrency limit, a failed start) is recorded behind a run in progress, never written over it.

The three writers of QUEUED (the event handler's capacity branch, the boot start's capacity branch and the failed-start queue) used
to overwrite the row whatever it showed. A live run's heartbeat is a compare-and-set on its status and start, so the overwrite made
the next heartbeat fail and the run stopped. ``queue_behind_run`` reads the row and writes a compare-and-set of what it read.

Every test that touches a row runs the real heartbeat (``sync_runner._touch_while_running``) afterwards where it matters, so "the run
was not disturbed" is the run's own check and not a restatement of the fake's rows."""
# ruff: noqa: ANN201, ANN202, ANN204
from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync import sync_runner as sr
from app.connectors.core.sync.resume_claim import (
    QueueResult,
    StartOutcome,
    queue_behind_run,
)
from app.connectors.core.sync.sync_coordinator import Admission, LocalSyncCoordinator
from app.connectors.services.event_service import EventService
from app.connectors_main import _queue_failed_start

LOG = logging.getLogger("queue_behind_run")
SYNC_START = 1_800_000_000_000
STOP_KEY = sr.SYNC_STOP_REQUESTED_FOR


def _now() -> int:
    return int(time.time() * 1000)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    rc.reset_pod_clock_state()
    rc.set_active_store(None)
    monkeypatch.delenv("PIPESHUB_APP_MAX_REPLICAS", raising=False)
    monkeypatch.delenv("PIPESHUB_APP_MAX_PODS", raising=False)
    # No coordinator wired: the one-process proof does not apply unless a test wires one.
    with patch("app.connectors.core.sync.sync_coordinator.get_coordinator", return_value=None):
        yield
    rc.reset_pod_clock_state()
    rc.set_active_store(None)


class Graph:
    """A graph whose row is a dict. ``update_node`` is the blind write the fix removed: it applies and is recorded as blind.
    ``on_read`` runs after the Nth read (1-based) and moves the row: the world changing between a read and a write."""

    def __init__(self, row: dict | None, *, fail_read: bool = False, on_read: dict[int, dict] | None = None):
        self.row = None if row is None else dict(row)
        self.fail_read = fail_read
        self.on_read = dict(on_read or {})
        self.reads = 0
        self.cas: list[tuple[dict, dict, bool]] = []
        self.blind: list[dict] = []

    async def get_document(self, cid=None, collection=None, raise_on_error=False, *, document_key=None):
        self.reads += 1
        if self.fail_read:
            raise ConnectionError("down")
        doc = None if self.row is None else dict(self.row)
        if self.reads in self.on_read:
            self.row.update(self.on_read.pop(self.reads))
        return doc

    async def update_node_fields_if_match(self, cid, collection, updates, expected):
        ok = self.row is not None and all(self.row.get(k) == v for k, v in expected.items())
        self.cas.append((dict(updates), dict(expected), ok))
        if ok:
            self.row.update(updates)
        return ok

    async def update_node(self, cid, collection, updates):
        self.blind.append(dict(updates))
        if self.row is not None:
            self.row.update(updates)
        return True

    @property
    def queued_writes(self) -> list[dict]:
        return [u for u, _e, ok in self.cas if ok and u.get("status") == "QUEUED"] + [u for u in self.blind if u.get("status") == "QUEUED"]


def _alive(**kw) -> dict:
    base = {"status": "SYNCING", "lastSyncStartedAtTimestamp": SYNC_START, "updatedAtTimestamp": _now() - 20_000, rc.HB_CLOCK: "store", "isActive": True}
    base.update(kw)
    return base


def _dead(**kw) -> dict:
    return _alive(**{"updatedAtTimestamp": _now() - 3 * 3600 * 1000, **kw})


def _idle(**kw) -> dict:
    base = {"status": "IDLE", "lastSyncStartedAtTimestamp": SYNC_START, "isActive": True}
    base.update(kw)
    return base


def _queue(g: Graph, **kw) -> QueueResult:
    return asyncio.run(queue_behind_run(g, "c1", logger=LOG, **kw))


async def _one_beat(g: Graph, started: int = SYNC_START, status: str = "SYNCING") -> bool:
    """One beat of the run's own heartbeat on ``g``. True when the run was superseded (its beat was refused)."""
    lost = []
    done = asyncio.Event()
    with patch.object(sr, "SYNC_HEARTBEAT_SECONDS", 0.01):
        task = asyncio.create_task(sr._touch_while_running(g, "c1", started, status, done, lambda: lost.append(True), LOG))
        await asyncio.sleep(0.15)
        done.set()
        await task
    return bool(lost)


def beat(g: Graph, **kw) -> bool:
    return asyncio.run(_one_beat(g, **kw))


# --- the table ---------------------------------------------------------------------------------------------------------------
def test_a_gone_connector_is_left_alone() -> None:
    g = Graph(None)
    assert _queue(g) is QueueResult.GONE
    assert not g.cas and not g.blind


@pytest.mark.parametrize("extra", [{"isActive": False}, {"isAuthenticated": False}, {"status": "DELETING"}])
def test_a_deleting_disabled_or_signed_out_connector_is_not_queued(extra) -> None:
    g = Graph(_idle(**extra))
    assert _queue(g) is QueueResult.DELETING
    assert not g.cas and not g.blind


@pytest.mark.parametrize("status", ["SYNCING", "FULL_SYNCING"])
def test_a_live_run_is_told_of_the_request_and_never_queued_over(status) -> None:
    g = Graph(_alive(status=status))
    assert _queue(g, full_sync=True) is QueueResult.OWED
    assert g.queued_writes == [] and g.blind == []
    assert [(u, e) for u, e, _ in g.cas] == [({"pendingResync": True}, {"status": status, "lastSyncStartedAtTimestamp": SYNC_START, STOP_KEY: None})]
    assert g.row["status"] == status and g.row["pendingResync"] is True and g.row["updatedAtTimestamp"] > _now() - 60_000
    assert beat(g, status=status) is False  # the run's own heartbeat still lands


def test_a_live_run_that_already_owes_a_catch_up_is_not_written_again() -> None:
    g = Graph(_alive(pendingResync=True))
    assert _queue(g) is QueueResult.OWED
    assert g.cas == [] and g.blind == []


@pytest.mark.parametrize("row", [_alive, _dead])
def test_a_run_a_person_asked_to_stop_records_nothing(row) -> None:
    g = Graph(row(**{STOP_KEY: SYNC_START}))
    assert _queue(g) is QueueResult.STOPPED
    assert g.cas == [] and g.blind == []
    assert "pendingResync" not in g.row


def test_a_dead_run_is_queued_over_with_a_compare_and_set_on_the_row_as_read() -> None:
    row = _dead()
    g = Graph(row)
    assert _queue(g) is QueueResult.QUEUED
    (updates, expected, ok), = g.cas
    assert ok and g.blind == []
    assert expected == {"status": "SYNCING", "lastSyncStartedAtTimestamp": SYNC_START, "updatedAtTimestamp": row["updatedAtTimestamp"], STOP_KEY: None}
    assert updates["status"] == "QUEUED" and updates["pendingResync"] is True and updates["isLocked"] is False
    assert isinstance(updates["queuedAtTimestamp"], int) and "pendingFullSync" not in updates


def test_a_dead_full_sync_is_queued_as_a_full_sync_and_unlocked() -> None:
    g = Graph(_dead(status="FULL_SYNCING", isLocked=True))
    assert _queue(g) is QueueResult.QUEUED
    assert g.row["status"] == "QUEUED" and g.row["pendingFullSync"] is True and g.row["isLocked"] is False and g.row["pendingResync"] is True


def test_a_heartbeat_between_the_read_and_the_write_refuses_the_queue_write_and_the_run_is_owed_instead() -> None:
    g = Graph(_dead(), on_read={1: {"updatedAtTimestamp": _now()}})
    assert _queue(g) is QueueResult.OWED
    assert g.queued_writes == [] and g.cas[0][2] is False  # the first compare-and-set (the queue write) was refused
    assert g.row["status"] == "SYNCING" and g.row["pendingResync"] is True


def test_a_stop_between_the_read_and_the_write_refuses_the_queue_write() -> None:
    g = Graph(_dead(), on_read={1: {STOP_KEY: SYNC_START}})
    assert _queue(g) is QueueResult.STOPPED
    assert g.queued_writes == [] and g.cas[0][2] is False and "pendingResync" not in g.row


def test_a_start_between_the_read_and_the_write_refuses_the_queue_write_for_an_idle_row() -> None:
    g = Graph(_idle(), on_read={1: {"status": "SYNCING", "lastSyncStartedAtTimestamp": SYNC_START + 5, "updatedAtTimestamp": _now()}})
    assert _queue(g) is QueueResult.OWED
    assert g.queued_writes == [] and g.cas[0][2] is False
    assert g.row["status"] == "SYNCING" and g.row["lastSyncStartedAtTimestamp"] == SYNC_START + 5


@pytest.mark.parametrize("status", ["IDLE", "QUEUED", "FAILED"])
def test_a_row_that_is_not_running_is_queued_with_a_compare_and_set_on_its_status_and_start(status) -> None:
    g = Graph(_idle(status=status))
    assert _queue(g, full_sync=True) is QueueResult.QUEUED
    (updates, expected, ok), = g.cas
    assert ok and expected == {"status": status, "lastSyncStartedAtTimestamp": SYNC_START}
    assert updates["status"] == "QUEUED" and updates["pendingResync"] is True and updates["pendingFullSync"] is True
    assert "isLocked" not in updates


def test_a_queued_row_keeps_its_place_in_the_queue() -> None:
    g = Graph(_idle(status="QUEUED", queuedAtTimestamp=42))
    assert _queue(g) is QueueResult.QUEUED
    assert g.row["queuedAtTimestamp"] == 42 and "queuedAtTimestamp" not in g.cas[0][0]


def test_an_incremental_request_does_not_write_the_full_sync_flag() -> None:
    g = Graph(_idle())
    assert _queue(g, full_sync=False) is QueueResult.QUEUED
    assert "pendingFullSync" not in g.row


def test_a_row_that_never_holds_still_is_unknown() -> None:
    g = Graph(_idle())

    async def refuse(cid, collection, updates, expected):
        g.cas.append((dict(updates), dict(expected), False))
        return False

    g.update_node_fields_if_match = refuse
    assert _queue(g) is QueueResult.UNKNOWN
    assert g.row["status"] == "IDLE" and g.reads == rc._BEGIN_ATTEMPTS and len(g.cas) == rc._BEGIN_ATTEMPTS


def test_a_row_that_cannot_be_read_is_unknown_and_nothing_is_written() -> None:
    g = Graph(_idle(), fail_read=True)
    assert _queue(g) is QueueResult.UNKNOWN
    assert g.cas == [] and g.blind == []


@pytest.mark.parametrize(("row", "expected"), [
    (_idle(status="IDLE"), QueueResult.NOT_OWED),
    (_idle(status="IDLE", pendingFullSync=True, pendingResync=True), QueueResult.QUEUED),
])
def test_a_boot_resume_is_queued_only_while_its_interrupted_full_sync_is_owed(row, expected) -> None:
    g = Graph(row)
    assert _queue(g, boot_resume=True) is expected


# --- a sole process ---------------------------------------------------------------------------------------------------------
def _sole_process(running_here: bool = False):
    coordinator = LocalSyncCoordinator(LOG)
    if running_here:
        coordinator._held["c1"] = MagicMock()
    return patch("app.connectors.core.sync.sync_coordinator.get_coordinator", return_value=coordinator)


def test_a_ghost_running_row_in_a_sole_process_that_holds_no_run_is_queued_for_the_drain() -> None:
    """At capacity this process holds no run of the connector, and no other process exists: the running row is a ghost (a failed IDLE write)."""
    row = _alive()  # a fresh heartbeat: only the proof says it is dead
    g = Graph(row)
    with _sole_process():
        assert _queue(g) is QueueResult.QUEUED
    assert g.row["status"] == "QUEUED" and g.row["pendingResync"] is True
    (_updates, expected, applied), = g.cas
    assert applied and expected["updatedAtTimestamp"] == row["updatedAtTimestamp"]  # a compare-and-set on the heartbeat as read
    # ... so a heartbeat landing between the read and the write refuses it, even for a ghost
    moving = Graph(_alive(), on_read={1: {"updatedAtTimestamp": _now()}})
    with _sole_process():
        assert _queue(moving) is QueueResult.QUEUED  # the re-read judges the row again: still a ghost of this sole process
    assert [ok for _u, _e, ok in moving.cas] == [False, True]


def test_a_sole_process_that_holds_the_run_owes_it_the_catch_up() -> None:
    g = Graph(_alive())
    with _sole_process(running_here=True):
        assert _queue(g) is QueueResult.OWED
    assert g.queued_writes == []


@pytest.mark.parametrize("env", [{"PIPESHUB_APP_MAX_REPLICAS": "2"}, {"PIPESHUB_APP_MAX_PODS": "3"}])
def test_with_more_than_one_replica_the_local_lease_proves_nothing(monkeypatch, env) -> None:
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    g = Graph(_alive())
    with _sole_process():
        assert _queue(g) is QueueResult.OWED
    assert g.queued_writes == []


def test_with_a_sync_executor_the_local_lease_proves_nothing() -> None:
    g = Graph(_alive())
    with _sole_process(), patch("app.edition_services.sync_executor_enabled", return_value=True):
        assert _queue(g) is QueueResult.OWED


# --- a store clock this process does not know -------------------------------------------------------------------------------------------------
def test_on_an_unknown_clock_a_heartbeat_inside_the_window_is_alive() -> None:
    rc.expect_store()
    g = Graph(_alive(updatedAtTimestamp=_now() - 10 * 60 * 1000))
    assert _queue(g) is QueueResult.OWED
    assert g.queued_writes == []


def test_on_an_unknown_clock_a_heartbeat_older_than_the_window_and_the_envelope_is_dead() -> None:
    """Never "alive for ever": past the stale window plus twice the supported clock envelope, on this pod's own clock."""
    rc.expect_store()
    old = _now() - (int(sr.stale_sync_after_ms()) + 2 * rc.CLOCK_ENVELOPE_SECONDS * 1000 + 60_000)
    g = Graph(_alive(updatedAtTimestamp=old))
    assert _queue(g) is QueueResult.QUEUED


def test_on_an_unknown_clock_a_heartbeat_just_past_the_window_is_still_inside_the_envelope() -> None:
    rc.expect_store()
    g = Graph(_alive(updatedAtTimestamp=_now() - (int(sr.stale_sync_after_ms()) + 60_000)))
    assert _queue(g) is QueueResult.OWED


# --- the three callers ------------------------------------------------------------------------------------------------------------
def _event_service(g: Graph) -> EventService:
    container = MagicMock()
    container.messaging_producer = AsyncMock()
    return EventService(MagicMock(spec=logging.Logger), container, g)


def _mark(g: Graph, **kw) -> bool:
    return asyncio.run(_event_service(g)._mark_queued("c1", **kw))


def _factory(g: Graph) -> StartOutcome:
    coordinator = MagicMock()
    coordinator.begin = AsyncMock(return_value=(Admission.AT_CAPACITY, None))
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={})
    store = SimpleNamespace(graph_provider=g)
    with patch.object(ConnectorFactory, "initialize_connector", new_callable=AsyncMock, return_value=MagicMock()), \
            patch("app.connectors.core.factory.connector_factory.get_coordinator", return_value=coordinator):
        _connector, outcome = asyncio.run(ConnectorFactory.start_sync_with_outcome(
            name="gmail", logger=LOG, data_store_provider=store, config_service=config, connector_id="c1", scope="personal", created_by="u1",
        ))
    return outcome


def _failed_start(g: Graph) -> None:
    asyncio.run(_queue_failed_start(g, LOG, "c1"))


CALLERS = ["mark_queued", "factory", "failed_start"]


def _call(caller: str, g: Graph):
    return {"mark_queued": _mark, "factory": _factory, "failed_start": _failed_start}[caller](g)


@pytest.mark.parametrize("caller", CALLERS)
def test_no_caller_writes_queued_over_a_live_run_and_the_run_goes_on(caller) -> None:
    g = Graph(_alive())
    result = _call(caller, g)
    assert g.queued_writes == [] and g.blind == []
    assert g.row["status"] == "SYNCING" and g.row["pendingResync"] is True
    assert beat(g) is False  # the run's next heartbeat lands: it is not superseded
    if caller == "factory":
        assert result is StartOutcome.COVERED
    if caller == "mark_queued":
        assert result is True


@pytest.mark.parametrize("caller", CALLERS)
def test_no_caller_records_a_request_on_a_run_that_was_asked_to_stop(caller) -> None:
    g = Graph(_alive(**{STOP_KEY: SYNC_START}))
    result = _call(caller, g)
    assert g.cas == [] and g.blind == [] and "pendingResync" not in g.row
    if caller == "factory":
        assert result is StartOutcome.COVERED


@pytest.mark.parametrize("caller", CALLERS)
def test_every_caller_queues_a_dead_run_and_an_idle_row(caller) -> None:
    for row in (_dead(), _idle()):
        g = Graph(row)
        result = _call(caller, g)
        assert g.row["status"] == "QUEUED" and g.row["pendingResync"] is True and g.blind == []
        if caller == "factory":
            assert result is StartOutcome.QUEUED


@pytest.mark.parametrize("caller", CALLERS)
def test_every_caller_queues_a_dead_full_sync_as_a_full_sync(caller) -> None:
    g = Graph(_dead(status="FULL_SYNCING", isLocked=True))
    _call(caller, g)
    assert g.row["pendingFullSync"] is True and g.row["isLocked"] is False and g.row["status"] == "QUEUED"


@pytest.mark.parametrize("caller", CALLERS)
def test_every_caller_queues_a_ghost_in_a_sole_process(caller) -> None:
    g = Graph(_alive())
    with _sole_process():
        _call(caller, g)
    assert g.row["status"] == "QUEUED" and g.blind == []


@pytest.mark.parametrize("caller", CALLERS)
def test_every_caller_refuses_a_row_that_moved_between_its_read_and_its_write(caller) -> None:
    g = Graph(_dead(), on_read={1: {"updatedAtTimestamp": _now()}})
    _call(caller, g)
    assert g.queued_writes == [] and g.row["status"] == "SYNCING"
    assert beat(g) is False


def _boom_on(g: Graph, name: str) -> Graph:
    async def boom(*_a, **_k):
        raise ConnectionError("store down")

    setattr(g, name, boom)
    return g


@pytest.mark.parametrize("boot_resume", [False, True])
def test_the_event_handler_redelivers_a_request_it_could_not_record(boot_resume) -> None:
    """A failed read, a failed queue write and a failed catch-up write are one case: acking the event would drop the request."""
    owed = {"pendingResync": True, "pendingFullSync": True}  # a boot resume still owed its full sync
    assert _mark(Graph(_idle(**owed), fail_read=True), boot_resume=boot_resume) is False
    assert _mark(_boom_on(Graph(_idle(**owed)), "update_node_fields_if_match"), boot_resume=boot_resume) is False
    if not boot_resume:  # a live run not yet owed the catch-up: its write fails
        assert _mark(_boom_on(Graph(_alive()), "update_node_fields_if_match")) is False


def test_the_helper_answers_unknown_for_a_store_error_and_never_raises() -> None:
    assert _queue(_boom_on(Graph(_idle()), "update_node_fields_if_match")) is QueueResult.UNKNOWN
    assert _queue(_boom_on(Graph(_alive()), "update_node_fields_if_match")) is QueueResult.UNKNOWN


def test_the_other_callers_treat_a_store_error_as_a_failed_start_or_log_it() -> None:
    assert _factory(_boom_on(Graph(_idle()), "update_node_fields_if_match")) is StartOutcome.FAILED
    _failed_start(_boom_on(Graph(_idle()), "update_node_fields_if_match"))  # logged, not raised


# --- a request refused over a live run: what is recorded, logged and counted ---------------------------------------------------------
def _refusals(emit) -> list[tuple[str, str, str]]:
    return [(c.kwargs["reason"], c.kwargs["trigger"], c.kwargs["connector"]) for c in emit.call_args_list if c.args[0] == "connector.sync.start_refused"]


def _refused_lines(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == "sync_start.refused"]


def test_a_full_sync_over_a_live_run_records_only_the_catch_up_and_says_so_at_warning(caplog) -> None:
    """The full sync is not recorded (a new write of the full-sync flag on a live row is a decision of its own): the catch-up is, as an
    incremental one, and the loss is a WARNING line and a counted reason, never silent."""
    g = Graph(_alive(type="gmail"))
    caplog.set_level(logging.INFO, logger=LOG.name)
    with patch("app.platform_events.emit") as emit:
        assert _mark(g, full_sync=True) is True  # the event handler: acked, counted
    assert g.row["pendingResync"] is True and "pendingFullSync" not in g.row and g.row["status"] == "SYNCING"
    assert _refusals(emit) == [("live_run_full_not_recorded", "event", "gmail")]
    with patch("app.platform_events.emit"):
        _queue(Graph(_alive(type="gmail")), full_sync=True)  # the same call with a logger that records
    (line,) = _refused_lines(caplog)
    assert line.levelno == logging.WARNING and line.reason == "live_run_full_not_recorded" and line.trigger == "event"


def test_a_full_sync_over_an_already_flagged_live_run_is_counted_too(caplog) -> None:
    g = Graph(_alive(type="gmail", pendingResync=True))
    caplog.set_level(logging.INFO, logger=LOG.name)
    with patch("app.platform_events.emit") as emit:
        assert _queue(g, full_sync=True) is QueueResult.OWED
    assert g.cas == [] and _refusals(emit) == [("live_run_full_not_recorded", "event", "gmail")]
    assert [r.levelno for r in _refused_lines(caplog)] == [logging.WARNING]


def test_an_incremental_request_over_a_live_run_is_an_info_line_and_counted_as_recorded(caplog) -> None:
    g = Graph(_alive(type="gmail"))
    caplog.set_level(logging.INFO, logger=LOG.name)
    with patch("app.platform_events.emit") as emit:
        _queue(g)
    assert _refusals(emit) == [("live_run_recorded", "event", "gmail")]
    assert [(r.levelno, r.reason) for r in _refused_lines(caplog)] == [(logging.INFO, "live_run_recorded")]


@pytest.mark.parametrize(("caller", "trigger"), [("mark_queued", "event"), ("factory", "boot"), ("failed_start", "failed_start")])
def test_the_count_is_split_by_the_caller_that_asked(caller, trigger) -> None:
    with patch("app.platform_events.emit") as emit:
        _call(caller, Graph(_alive(type="gmail")))
    assert _refusals(emit) == [("live_run_recorded", trigger, "gmail")]


def test_the_event_handler_drops_the_intent_of_a_connector_that_is_deleting() -> None:
    g = Graph(_idle(status="DELETING", pendingResync=True))
    svc = _event_service(g)
    with patch.object(svc, "_drop_queued_intent", AsyncMock()) as drop:
        assert asyncio.run(svc._mark_queued("c1")) is True
    drop.assert_awaited_once()
    assert g.queued_writes == []


@pytest.mark.parametrize(("row", "expected"), [
    (None, StartOutcome.COVERED),
    (_idle(status="DELETING"), StartOutcome.COVERED),
    (_idle(isActive=False), StartOutcome.COVERED),
])
def test_the_factory_never_reports_a_failed_start_for_a_connector_that_is_gone_or_deleting(row, expected) -> None:
    """FAILED would send the caller to queue it again: a wasted round and a misleading line."""
    g = Graph(row)
    assert _factory(g) is expected
    assert g.queued_writes == []


def test_the_factory_reports_a_failed_start_only_when_the_row_could_not_be_read() -> None:
    assert _factory(Graph(_idle(), fail_read=True)) is StartOutcome.FAILED


def test_a_refused_request_is_logged_and_counted() -> None:
    g = Graph(_alive(type="gmail"))
    with patch("app.platform_events.emit") as emit:
        _queue(g)
    emit.assert_any_call("connector.sync.start_refused", connector="gmail", reason="live_run_recorded", trigger="event")
    g2 = Graph(_alive(type="gmail", **{STOP_KEY: SYNC_START}))
    with patch("app.platform_events.emit") as emit:
        _queue(g2)
    emit.assert_any_call("connector.sync.start_refused", connector="gmail", reason="live_run_stopped", trigger="event")


# --- a pod-clock heartbeat while this process does not know the store's clock --------------------------------------------------------
def test_on_a_pending_store_a_pod_clock_heartbeat_is_bounded_too(monkeypatch) -> None:
    """Nobody notes a pod-clock heartbeat while the store is pending, so without the bound a row written then would be alive for ever."""
    monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", "2")
    rc.expect_store()
    old = _alive(**{rc.HB_CLOCK: "pod", "updatedAtTimestamp": _now() - 10 * 3600 * 1000})
    assert _queue(Graph(old)) is QueueResult.QUEUED
    inside = _alive(**{rc.HB_CLOCK: "pod", "updatedAtTimestamp": _now() - 10 * 60 * 1000})
    assert _queue(Graph(inside)) is QueueResult.OWED
    bound = int(sr.stale_sync_after_ms()) + 2 * rc.CLOCK_ENVELOPE_SECONDS * 1000
    assert _queue(Graph(_alive(**{rc.HB_CLOCK: "pod", "updatedAtTimestamp": _now() - bound - 5_000}))) is QueueResult.QUEUED
    assert _queue(Graph(_alive(**{rc.HB_CLOCK: "pod", "updatedAtTimestamp": _now() - bound + 30_000}))) is QueueResult.OWED


def test_without_a_claim_store_both_clock_kinds_of_row_are_bounded(monkeypatch) -> None:
    monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", "2")
    rc.own_clock_only()
    for clock in ("store", "pod"):
        assert _queue(Graph(_alive(**{rc.HB_CLOCK: clock, "updatedAtTimestamp": _now() - 10 * 3600 * 1000}))) is QueueResult.QUEUED
        assert _queue(Graph(_alive(**{rc.HB_CLOCK: clock, "updatedAtTimestamp": _now() - 60_000}))) is QueueResult.OWED


def test_a_store_clock_this_process_knows_leaves_a_pod_clock_row_to_the_notes(monkeypatch) -> None:
    """With the store's clock known, a pod-clock heartbeat is dead only by a reader's note (``run_looks_dead``): no bound of this helper's."""
    monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", "2")
    assert _queue(Graph(_alive(**{rc.HB_CLOCK: "pod", "updatedAtTimestamp": _now() - 10 * 3600 * 1000}))) is QueueResult.OWED


# --- a row that moves between the read and the write ---------------------------------------------------------------------------------
def test_a_run_that_ends_between_the_read_and_the_catch_up_write_is_queued_not_dropped() -> None:
    """The catch-up write is refused (the run ended): the request is asked again of the row as it is now, and queued."""
    g = Graph(_alive(), on_read={1: {"status": "IDLE", "updatedAtTimestamp": _now()}})
    assert _queue(g) is QueueResult.QUEUED
    assert g.row["status"] == "QUEUED" and g.row["pendingResync"] is True


def test_a_run_replaced_between_the_read_and_the_catch_up_write_is_owed_the_catch_up() -> None:
    g = Graph(_alive(), on_read={1: {"lastSyncStartedAtTimestamp": SYNC_START + 99, "updatedAtTimestamp": _now()}})
    assert _queue(g) is QueueResult.OWED
    assert g.row["lastSyncStartedAtTimestamp"] == SYNC_START + 99 and g.row["pendingResync"] is True and g.queued_writes == []


# --- who may ask for a full sync -----------------------------------------------------------------------------------------------------
def test_the_boot_capacity_branch_and_the_failed_start_queue_never_ask_for_a_full_sync() -> None:
    for call in (_factory, _failed_start):
        g = Graph(_idle())
        call(g)
        assert g.row["status"] == "QUEUED" and "pendingFullSync" not in g.row


def test_the_event_handler_carries_a_full_sync_request_to_a_queued_row() -> None:
    g = Graph(_idle())
    assert _mark(g, full_sync=True) is True
    assert g.row["pendingFullSync"] is True and g.row["status"] == "QUEUED"


# --- a boot resume that is no longer owed -----------------------------------------------------------------------------------------------
def test_the_event_handler_hands_boot_resume_to_the_helper() -> None:
    """A stop that cleared the request after the handler's own check leaves nothing owed: the capacity branch queues nothing."""
    g = Graph(_idle(pendingFullSync=True, pendingResync=False))
    assert _mark(g, boot_resume=True) is True
    assert g.queued_writes == [] and g.cas == []


def test_a_boot_resume_that_is_not_owed_records_nothing_even_on_a_live_run() -> None:
    g = Graph(_alive(pendingFullSync=False, pendingResync=False))
    assert _queue(g, boot_resume=True) is QueueResult.NOT_OWED
    assert g.cas == [] and g.blind == []
