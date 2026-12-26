"""A pod-clock start mark only says "about then" (it expires, and the correction is retried), and the start-up sweep skips
exactly the runs that are alive in this process.

What went wrong before:
- a row left ``syncStartClock=pod`` (the correction missed) covered its connector on every later boot, for good;
- the sweep's "started here" skip was a loose mark: a user-link pass set it, a licensed start did not;
- an older pod's run start left the previous run's corrected store time on the row, and readers took it for the new run's."""
# ruff: noqa: ANN202
from __future__ import annotations

import asyncio
import logging
import time as _time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync.resume_claim import (
    OWED_ALWAYS,
    PgResumeClaimStore,
    ResumeClaim,
    ResumeJob,
    StartOutcome,
)
from app.connectors.core.sync.sync_coordinator import Admission, LocalSyncCoordinator
from tests.support.resume_fake_pg import FakePg
from tests.support.resume_world import run_virtual
from tests.unit.test_connectors_main import _make_container

LOG = logging.getLogger("unknown_start_and_sweep")


@pytest.fixture(autouse=True)
def _clean():
    rc.reset_pod_clock_state()
    rc.set_active_store(None)
    yield
    rc.reset_pod_clock_state()
    rc.set_active_store(None)


# --- the unknown start is bounded, liveness is the lease or the heartbeat ---------------------------------------------------------
def _decide(owed: int, started_rel_boot_s: float, *, unknown: bool = True, status: str = "IDLE", leased: bool | None = None,
            wait_s: float = 300.0, heartbeat_age_s: float = 10.0, heartbeat_pod: bool = False, hb_seen_age_s: float | None = None) -> list:
    """What a pod that booted ``wait_s`` ago does with a row whose start (pod clock when ``unknown``) was ``started_rel_boot_s`` after its boot."""
    from app.connectors_main import _row_view

    async def go():
        pg = FakePg(0.05)
        store = PgResumeClaimStore(LOG, pg.client(0), 3)
        with patch.object(rc, "time", SimpleNamespace(time=lambda: pg.now_ms() / 1000, monotonic=lambda: asyncio.get_running_loop().time())):
            return await run(pg, store)

    async def run(pg, store):
        store.boot_ms = await store.open_check()
        await asyncio.sleep(wait_s)
        now = pg.now_ms()
        row = {"status": status, "lastSyncStartedAtTimestamp": store.boot_ms + int(started_rel_boot_s * 1000),
               "updatedAtTimestamp": now - int(heartbeat_age_s * 1000), "syncStartClock": "pod" if unknown else "store"}
        if heartbeat_pod:
            row["syncHeartbeatClock"] = "pod"
            if hb_seen_age_s is not None:
                row["syncHeartbeatSeen"] = row["updatedAtTimestamp"]
                row["syncHeartbeatSeenAt"] = now - int(hb_seen_age_s * 1000)
        published: list = []

        async def read_row():
            view = _row_view(row)
            return view if leased is None else _with_lease(view, leased)

        async def publish(token):
            published.append(token)
            return StartOutcome.STARTED

        async def never(*a):
            raise AssertionError

        claim = ResumeClaim(LOG, store)
        await claim.resume_one(ResumeJob("c1", owed, read_row, publish, never))
        await claim.close()
        return published

    return run_virtual(go)


def _with_lease(view, leased):
    from dataclasses import replace

    return replace(view, leased=leased)


@pytest.mark.parametrize(("started_rel_boot_s", "resumed"), [(-300, False), (-540, False), (-660, True), (-3600, True), (-7200, True)])
def test_an_always_owed_connector_with_an_idle_pod_clock_start_is_covered_only_for_the_skew_the_contract_allows(started_rel_boot_s, resumed) -> None:
    """A webhook connector whose last (pod-clock) start was long before this boot is caught up: the mark never covers it for good."""
    assert bool(_decide(OWED_ALWAYS, started_rel_boot_s)) is resumed


@pytest.mark.parametrize(("started_rel_boot_s", "resumed"), [(-60, False), (-1500, False), (-1700, False), (-2700, True), (-7200, True)])
def test_a_connector_with_nothing_owed_and_an_old_pod_clock_start_is_resumed_once_the_marker_window_has_passed(started_rel_boot_s, resumed) -> None:
    assert bool(_decide(0, started_rel_boot_s)) is resumed


def test_the_same_old_start_on_the_store_clock_decides_as_the_pod_clock_one_does_beyond_the_skew() -> None:
    assert bool(_decide(OWED_ALWAYS, -3600, unknown=False)) is True


def test_a_running_row_behind_a_pod_clock_stamp_is_alive_only_while_its_lease_is_held() -> None:
    """The mark says nothing about the run: a held lease serves the resume (nothing is published), a lapsed one is a dead run's row."""
    assert _decide(OWED_ALWAYS, -300, status="SYNCING", leased=True) == []  # a live run that began about this boot serves the resume
    # a store-clock start long before the boot: a catch-up is owed, and it is recorded on the row, not published behind the live run
    # (``test_live_run_catch_up.py``)
    assert _decide(OWED_ALWAYS, -3600, status="SYNCING", leased=True, unknown=False) == []
    assert _decide(OWED_ALWAYS, -3600, status="SYNCING", leased=True) == [], "a pod-clock start says nothing of when: the live run serves it"
    assert len(_decide(OWED_ALWAYS, -3600, status="SYNCING", leased=False)) == 1


def test_a_running_row_behind_a_pod_clock_stamp_with_no_lease_reading_follows_the_heartbeat() -> None:
    assert len(_decide(OWED_ALWAYS, -3600, status="SYNCING", leased=None, heartbeat_age_s=3600)) == 1  # the heartbeat has stopped
    assert _decide(OWED_ALWAYS, -300, status="SYNCING", leased=None, heartbeat_age_s=10) == []  # moving: alive


# --- the correction is retried ---------------------------------------------------------------------------------------------------
class _Rows:
    """A graph whose row shows a run's start only after ``lands_after`` reads (its start write is in flight), and can fail first."""

    def __init__(self, row: dict | None, *, lands_after: int = 0, fail_first: int = 0) -> None:
        self.gone = row is None
        self.row, self.lands_after, self.fail_first, self.calls = row or {}, lands_after, fail_first, 0
        self.pending = dict(self.row)

    def _tick(self) -> None:
        self.calls += 1
        if self.calls > self.lands_after and self.pending:
            self.row.update(self.pending)
            self.pending = {}

    async def update_node_fields_if_match(self, key, collection, updates, expected):
        self._tick()
        if self.fail_first:
            self.fail_first -= 1
            raise RuntimeError("graph down")
        if any(self.row.get(k) != v for k, v in expected.items()):
            return False
        self.row.update(updates)
        return True

    async def get_document(self, key, collection, raise_on_error=False):
        return None if self.gone else {"id": key, **self.row}


async def _open_store(skew: float = 300.0):
    pg = FakePg(0.0)
    pg.skew = skew
    store = PgResumeClaimStore(LOG, pg.client(0), 3)
    store.boot_ms = await store.open_check()
    rc.set_active_store(store)
    return pg, store


async def _stamp_before_the_store():
    rc.expect_store()
    stamp = rc.run_start_stamp("c1")
    _, store = await _open_store()
    rc.store_decided()
    return stamp, store


async def test_a_correction_whose_start_write_has_not_landed_is_retried_until_it_lands_and_is_then_written() -> None:
    from app.connectors_main import (
        _Built,
        _correct_pod_clock_starts,
        _retry_pod_clock_corrections,
    )

    stamp, store = await _stamp_before_the_store()
    rows = _Rows({}, lands_after=3)
    rows.pending = {"lastSyncStartedAtTimestamp": stamp, "syncStartClock": "pod"}
    built = [_Built("o", "c1", "s3", {}, MagicMock(), rows)]
    assert await _correct_pod_clock_starts(built, store, LOG) is True, "the row does not show the start yet: something is left to retry"
    with patch("app.connectors_main._CORRECTION_PAUSES", (0.01,)):
        await asyncio.wait_for(_retry_pod_clock_corrections(built, store, LOG), 5)
    assert rows.row["syncStartClock"] == "store"
    assert rows.row["syncStartedAtStore"] == stamp + store.clock_offset_ms
    assert rows.row["syncStartedAtStoreFor"] == stamp
    assert rc.uncorrected_pod_clock_start("c1") is None


async def test_a_correction_that_failed_is_retried() -> None:
    from app.connectors_main import (
        _Built,
        _correct_pod_clock_starts,
        _retry_pod_clock_corrections,
    )

    stamp, store = await _stamp_before_the_store()
    rows = _Rows({"lastSyncStartedAtTimestamp": stamp, "syncStartClock": "pod"}, fail_first=2)
    built = [_Built("o", "c1", "s3", {}, MagicMock(), rows)]
    assert await _correct_pod_clock_starts(built, store, LOG) is True
    with patch("app.connectors_main._CORRECTION_PAUSES", (0.01,)):
        await asyncio.wait_for(_retry_pod_clock_corrections(built, store, LOG), 5)
    assert rows.row["syncStartClock"] == "store" and rc.uncorrected_pod_clock_start("c1") is None


async def test_a_correction_gives_up_when_the_row_shows_a_later_start_or_is_gone_and_writes_nothing() -> None:
    from app.connectors_main import _Built, _correct_pod_clock_starts

    stamp, store = await _stamp_before_the_store()
    newer = _Rows({"lastSyncStartedAtTimestamp": stamp + 60_000, "syncStartClock": "store"})
    assert await _correct_pod_clock_starts([_Built("o", "c1", "s3", {}, MagicMock(), newer)], store, LOG) is False
    assert "syncStartedAtStore" not in newer.row and rc.uncorrected_pod_clock_start("c1") is None
    rc.run_start_stamp("c1")  # not decided -> would be pod; decide it is, by hand
    rc.expect_store()
    stamp2 = rc.run_start_stamp("c1")
    rc.store_decided()
    gone = _Rows(None)
    assert await _correct_pod_clock_starts([_Built("o", "c1", "s3", {}, MagicMock(), gone)], store, LOG) is False
    assert rc.uncorrected_pod_clock_start("c1") is None
    assert stamp2


# --- a stale store time from an earlier run is not read for a later start ----------------------------------------------------------
@pytest.mark.parametrize("owed", [0, OWED_ALWAYS])
def test_an_older_pods_run_start_is_not_read_as_the_previous_runs_store_time(owed) -> None:
    """A pod of this version corrected a pod-clock start two hours ago. A pod of the previous version then ran the connector for a
    minute (writing only ``lastSyncStartedAtTimestamp``). The connector just ran: it is not published again."""
    from app.connectors_main import _row_view

    async def go():
        pg = FakePg(0.05)
        store = PgResumeClaimStore(LOG, pg.client(0), 3)
        with patch.object(rc, "time", SimpleNamespace(time=lambda: pg.now_ms() / 1000, monotonic=lambda: asyncio.get_running_loop().time())):
            return await run(pg, store)

    async def run(pg, store):
        store.boot_ms = await store.open_check()
        await asyncio.sleep(120.0)
        now = pg.now_ms()
        run_before = now - 7_200_000
        row = {"status": "IDLE", "lastSyncStartedAtTimestamp": now - 60_000, "syncStartClock": "store",
               "syncStartedAtStore": run_before + 5000, "syncStartedAtStoreFor": run_before}
        published = []

        async def read_row():
            return _row_view(row)

        async def publish(token):
            published.append(token)
            return StartOutcome.STARTED

        async def never(*a):
            raise AssertionError

        claim = ResumeClaim(LOG, store)
        await claim.resume_one(ResumeJob("c1", owed, read_row, publish, never))
        await claim.close()
        return published, _row_view(row).last_started_ms - now

    published, age = run_virtual(go)
    assert not published, "the connector that ran 60 s ago was published again"
    assert age == -60_000


def test_a_store_time_counts_for_the_start_it_was_made_for() -> None:
    from app.connectors_main import _row_view

    row = {"status": "IDLE", "lastSyncStartedAtTimestamp": 1000, "syncStartClock": "store", "syncStartedAtStore": 1300, "syncStartedAtStoreFor": 1000}
    assert _row_view(row).last_started_ms == 1300
    assert _row_view({**row, "syncStartedAtStoreFor": 900}).last_started_ms == 1000, "the time belongs to an earlier start"
    assert _row_view({**row, "syncStartedAtStoreFor": None}).last_started_ms == 1000, "an older pod wrote the row"


# --- the sweep skips exactly the runs alive in this process ------------------------------------------------------------------------
class _Graph:
    def __init__(self, rows: dict[str, dict]) -> None:
        self.rows = rows
        self.written: list[dict] = []

    async def get_all_orgs(self, *a, **k):
        return [{"_key": "o1", "id": "o1"}]

    async def get_nodes_by_field_in(self, collection, field, values, fields):
        await asyncio.sleep(0.02)
        return [{"id": k, "orgId": "o1", **{f: r.get(f) for f in fields if f not in ("id", "orgId")}}
                for k, r in self.rows.items() if r.get(field) in values]

    async def batch_upsert_nodes(self, payloads, collection):
        for p in payloads:
            self.written.append(dict(p))
            self.rows.setdefault(p["id"], {"orgId": "o1"}).update({k: v for k, v in p.items() if k != "id"})
        return True

    async def get_document(self, key, collection, raise_on_error=False):
        r = self.rows.get(key)
        return {"id": key, **r} if r is not None else None

    async def update_node_fields_if_match(self, key, collection, updates, expected):
        r = self.rows.get(key)
        if r is None or any(r.get(k) != v for k, v in expected.items()):
            return False
        r.update(updates)
        return True


async def _deferred(start_meanwhile, open_after: float = 0.6):
    """The real ``_sweep_stale_state`` with the store opening late (the sweep is deferred behind it), the real ``reset_stale_sync_state``
    and OSS's ``LocalSyncCoordinator`` (one process: the sweep resets every running row it does not skip)."""
    from app.connectors_main import _sweep_stale_state

    coordinator = LocalSyncCoordinator(LOG)
    graph = _Graph({"crashed": {"orgId": "o1", "status": "SYNCING", "isLocked": False}})
    container = _make_container()
    container.resume_store_task = None
    store = SimpleNamespace(clock_offset_ms=0)

    async def open_claim_store(app_container, logger):
        await asyncio.sleep(open_after)
        rc.set_active_store(store)
        return store

    with (
        patch("app.connectors_main.SWEEP_STORE_WAIT_SECONDS", 0.2),
        patch("app.connectors_main._open_claim_store", open_claim_store),
        patch("app.connectors_main.resume_without_claim", lambda: False),
        patch("app.connectors_main.get_coordinator", lambda: coordinator),
    ):
        await _sweep_stale_state(container, graph, LOG)
        await start_meanwhile(graph, coordinator)
        sweep = getattr(container, "resume_sweep_task", None)
        if isinstance(sweep, asyncio.Task):
            await asyncio.wait_for(sweep, 10)
    return graph


def _reset(graph) -> list[str]:
    return sorted(p["id"] for p in graph.written if p.get("status") == "IDLE")


async def test_a_drain_run_written_by_the_products_writer_is_not_reset() -> None:
    from app.connectors.core.sync.sync_runner import write_app_status

    async def drain_run(graph, coordinator):
        adm, _ = await coordinator.begin("drained")
        assert adm is Admission.GRANTED
        graph.rows["drained"] = {"orgId": "o1", "status": "QUEUED", "isLocked": False}
        await write_app_status(graph, LOG, "drained", "SYNCING", run_started=True, raise_on_error=True)

    graph = await _deferred(drain_run)
    assert _reset(graph) == ["crashed"]


async def test_a_licensed_start_redeemed_when_the_store_opens_is_not_reset_by_the_deferred_sweep() -> None:
    """The licensed start holds its lease before ``begin_licence`` writes the row, and the full-sync prep runs before the run's own start
    write: the row is FULL_SYNCING and locked for seconds with no start stamp of the run."""

    async def licensed(graph, coordinator):
        graph.rows["licensed"] = {"orgId": "o1", "status": "IDLE", "isLocked": False, rc.BOOT_RESUME_TOKEN: None}

        async def consumer():
            while rc.active_store() is None:  # noqa: ASYNC110 - the store opens on its own task: polled like the consumer's redelivery
                await asyncio.sleep(0.005)
            adm, _ = await coordinator.begin("licensed")
            assert adm is Admission.GRANTED
            assert await rc.begin_licence(graph, "licensed", "tok-prev", "FULL_SYNCING") is True
            graph.rows["licensed"]["isLocked"] = True
            await asyncio.sleep(2.0)  # the full-sync prep

        asyncio.get_running_loop().create_task(consumer())

    graph = await _deferred(licensed)
    assert _reset(graph) == ["crashed"], f"the deferred sweep reset a licensed start this process began: {graph.rows['licensed']}"
    assert graph.rows["licensed"]["isLocked"] is True


async def test_a_user_link_pass_on_a_crash_left_row_does_not_stop_the_sweep_from_resetting_it() -> None:
    """A user-link pass is not a sync and holds no lease: it must not make the sweep leave a dead SYNCING row (single replica: nothing
    else frees it before the next boot)."""
    from tests.unit.services.messaging.test_entity_handler import (
        _connector,
        _link_service,
    )

    async def link_pass(graph, coordinator):
        now = int(_time.time() * 1000)
        graph.rows["crashleft"] = {"orgId": "o1", "status": "SYNCING", "isLocked": False, "isActive": True,
                                   "updatedAtTimestamp": now - 60_000, "lastSyncStartedAtTimestamp": now - 600_000}
        svc = _link_service({"crashleft": _connector()})
        svc.graph_provider.get_document = graph.get_document
        svc.graph_provider.batch_upsert_nodes = graph.batch_upsert_nodes
        with patch("app.services.messaging.kafka.handlers.entity._LINK_DEBOUNCE_SEC", 0), \
                patch("app.services.messaging.kafka.handlers.entity.get_coordinator", return_value=None):
            assert await svc._link_connector("crashleft") is True

    graph = await _deferred(link_pass)
    assert "crashleft" in _reset(graph), f"the crash-left SYNCING row was skipped after a user-link pass: {graph.rows['crashleft']}"


async def test_a_run_this_process_started_whose_lease_is_gone_is_reset_like_any_dead_row() -> None:
    async def died(graph, coordinator):
        _, lease = await coordinator.begin("died")
        graph.rows["died"] = {"orgId": "o1", "status": "SYNCING", "isLocked": False}
        await coordinator.end(lease)  # the run's task is gone and left SYNCING behind

    graph = await _deferred(died)
    assert _reset(graph) == ["crashed", "died"]


async def test_a_run_whose_task_is_alive_without_a_lease_entry_is_skipped() -> None:
    """``is_running_here`` is the lease or the live task (the coordinator's own word for "alive in this process")."""

    async def alive(graph, coordinator):
        graph.rows["alive"] = {"orgId": "o1", "status": "SYNCING", "isLocked": False}
        await coordinator.begin("alive")

    assert _reset(await _deferred(alive)) == ["crashed"]


def test_the_sweeps_check_of_a_coordinator_that_cannot_answer_is_that_the_run_is_alive() -> None:
    from app.connectors_main import _running_here

    broken = MagicMock()
    broken.is_running_here = MagicMock(side_effect=RuntimeError("boom"))
    assert _running_here(broken, "c") is True, "fail closed: an unreadable answer leaves the row"
    assert _running_here(None, "c") is False
    assert _running_here(MagicMock(), "c") is False, "only a plain True counts"


# --- the writers of the clock fields, and the decision's use of an unknown start (each is a rule a later reader depends on) --------------
async def test_the_user_link_pass_marks_a_start_taken_before_the_store_clock_was_known() -> None:
    from tests.unit.services.messaging.test_entity_handler import (
        _connector,
        _link_service,
    )

    rows = _Graph({"c1": {"orgId": "o1", "status": "IDLE", "isActive": True}})
    svc = _link_service({"c1": _connector()})
    svc.graph_provider.get_document = rows.get_document
    svc.graph_provider.batch_upsert_nodes = rows.batch_upsert_nodes
    rc.expect_store()  # the store is not open: the pod's clock is the only one
    with patch("app.services.messaging.kafka.handlers.entity._LINK_DEBOUNCE_SEC", 0), \
            patch("app.services.messaging.kafka.handlers.entity.get_coordinator", return_value=None):
        assert await svc._link_connector("c1") is True
    start = next(p for p in rows.written if "lastSyncStartedAtTimestamp" in p)
    assert start["syncStartClock"] == "pod" and start["syncStartedAtStore"] is None and start["syncStartedAtStoreFor"] is None
    rc.store_decided()
    rows.written.clear()
    with patch("app.services.messaging.kafka.handlers.entity._LINK_DEBOUNCE_SEC", 0), \
            patch("app.services.messaging.kafka.handlers.entity.get_coordinator", return_value=None):
        assert await svc._link_connector("c1") is True
    assert next(p for p in rows.written if "lastSyncStartedAtTimestamp" in p)["syncStartClock"] == "store"


async def test_a_run_start_written_by_the_products_writer_is_marked_with_the_clock_it_is_on() -> None:
    from app.connectors.core.sync.sync_runner import write_app_status

    graph = _Graph({"c1": {"orgId": "o1", "status": "IDLE"}})
    rc.expect_store()
    await write_app_status(graph, LOG, "c1", "SYNCING", run_started=True, raise_on_error=True)
    assert graph.rows["c1"]["syncStartClock"] == "pod"
    rc.store_decided()
    await write_app_status(graph, LOG, "c1", "SYNCING", run_started=True, raise_on_error=True)
    assert graph.rows["c1"]["syncStartClock"] == "store" and graph.rows["c1"]["syncStartedAtStore"] is None
    await write_app_status(graph, LOG, "c1", "SYNCING", raise_on_error=True)  # a heartbeat or a finish keeps the mark of the start
    assert "syncStartClock" not in graph.written[-1]


async def test_a_run_start_names_the_pod_that_started_it_and_a_heartbeat_keeps_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The start-up sweep and the stop route tell a run this pod's previous process left by it."""
    from app.connectors.core.sync.sync_runner import write_app_status

    monkeypatch.setenv("HOSTNAME", "app-7f9c-abcde")
    graph = _Graph({"c1": {"orgId": "o1", "status": "IDLE", "syncRunPod": "app-older"}})
    rc.store_decided()
    await write_app_status(graph, LOG, "c1", "SYNCING", run_started=True, raise_on_error=True)
    assert graph.rows["c1"]["syncRunPod"] == "app-7f9c-abcde"
    await write_app_status(graph, LOG, "c1", "SYNCING", raise_on_error=True)
    assert "syncRunPod" not in graph.written[-1]


async def test_a_licensed_start_clears_the_marks_an_earlier_run_left() -> None:
    graph = _Graph({"c1": {"orgId": "o1", "status": "IDLE", rc.BOOT_RESUME_TOKEN: None, "syncStartClock": "pod",
                           "syncStartedAtStore": 5, "syncStartedAtStoreFor": 4}})
    assert await rc.begin_licence(graph, "c1", "tok", "SYNCING") is True
    row = graph.rows["c1"]
    assert (row["syncStartClock"], row["syncStartedAtStore"], row["syncStartedAtStoreFor"]) == ("store", None, None)


def _claim_at(boot_gap_s: float = 300.0):
    async def make():
        pg = FakePg(0.0)
        store = PgResumeClaimStore(LOG, pg.client(0), 3)
        store.boot_ms = 1_000_000_000
        store.clock_offset_ms = 0
        return ResumeClaim(LOG, store)

    return run_virtual(make)


def _view(started_rel_boot_s: float, **kw):
    return rc.RowView(last_started_ms=1_000_000_000 + int(started_rel_boot_s * 1000), start_unknown=True, **kw)


@pytest.mark.parametrize(("rel", "visible"), [(-300, True), (-540, True), (-660, False), (-7200, False)])
def test_a_takeover_sees_an_unknown_start_only_within_the_skew_of_the_boot_for_an_always_owed_connector(rel, visible) -> None:
    claim = _claim_at()
    assert claim._start_visible(OWED_ALWAYS, 0, _view(rel)) is visible


@pytest.mark.parametrize(("rel", "serves"), [(-300, False), (-660, False), (-7200, False), (7200, False)])
def test_a_live_run_behind_an_unknown_start_serves_an_always_owed_resume_never(rel, serves) -> None:
    """A pod-clock start says nothing of when: an always-owed connector's live run is never its resume's start, whatever the stamp. The
    catch-up it owes is recorded on the run's row and run after it."""
    claim = _claim_at()
    assert claim._serves_the_resume(OWED_ALWAYS, _view(rel, status="SYNCING", leased=True)) is serves


@pytest.mark.parametrize("rel", [-300, -7200])
def test_a_live_run_behind_a_store_clock_start_serves_an_always_owed_resume_only_when_it_began_since_the_boot(rel) -> None:
    claim = _claim_at()
    view = rc.RowView(status="SYNCING", leased=True, last_started_ms=1_000_000_000 + rel * 1000)
    assert claim._serves_the_resume(OWED_ALWAYS, view) is False  # begun before the boot: a catch-up is owed


# --- the window never decides about a live run, and a clock off by more than the window only delays or skips ------------------------------------
@pytest.mark.parametrize("owed", [0, OWED_ALWAYS])
@pytest.mark.parametrize("rel", [-86400, -900, 900, 86400])
def test_a_live_run_behind_a_pod_clock_start_is_never_resumed_whatever_the_clock_says(rel, owed) -> None:
    assert _decide(owed, rel, status="SYNCING", leased=True) == []
    assert _decide(owed, rel, status="FULL_SYNCING", leased=None, heartbeat_age_s=5) == [], "no lease reading: a fresh heartbeat is alive"


@pytest.mark.parametrize("owed", [0, OWED_ALWAYS])
@pytest.mark.parametrize("rel", [-86400, -900, 900, 86400])
def test_a_dead_run_behind_a_pod_clock_start_is_resumed_whatever_the_clock_says(rel, owed) -> None:
    assert len(_decide(owed, rel, status="SYNCING", leased=False)) == 1
    assert len(_decide(owed, rel, status="SYNCING", leased=None, heartbeat_age_s=7200)) == 1


@pytest.mark.parametrize("owed", [0, OWED_ALWAYS])
@pytest.mark.parametrize("rel", [900, 86400])
def test_an_idle_row_whose_pod_clock_is_far_ahead_is_only_delayed_never_run_again(rel, owed) -> None:
    assert _decide(owed, rel) == [], "a start 'in the future' reads as since this boot: covered (a delay), not a second run"


async def test_the_correction_task_stops_cleanly_when_cancelled_and_never_blocks_the_caller() -> None:
    from app.connectors_main import _Built, _retry_pod_clock_corrections

    stamp, store = await _stamp_before_the_store()
    rows = _Rows({}, lands_after=10**9)
    rows.pending = {"lastSyncStartedAtTimestamp": stamp, "syncStartClock": "pod"}
    built = [_Built("o", "c1", "s3", {}, MagicMock(), rows)]
    task = asyncio.get_running_loop().create_task(_retry_pod_clock_corrections(built, store, LOG))
    await asyncio.sleep(0.05)  # the caller was not held by it
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


# --- a pod clock outside the supported envelope (300 s) is an operator signal, measured per pod ------------------------------------------------
class _ClockShim:
    """A virtual clock for ``resume_claim.time``: nothing reads the wall clock, so an offset measured against it is exact."""

    def __init__(self, now_s: float = 1_000_000.0) -> None:
        self.now = now_s

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now


@pytest.mark.parametrize(("skew", "alarm"), [(0.0, False), (299.0, False), (300.0, False), (301.0, True), (-301.0, True), (900.0, True), (-86400.0, True)])
async def test_a_pod_whose_clock_is_more_than_the_envelope_from_the_stores_alarms(skew, alarm, caplog) -> None:
    """Absolute, per pod: each pod measures its own offset to the store's clock (at the store's open and at every later measure) and
    alarms beyond 300 s. The clock is a virtual one, so the offset is exactly the skew."""
    from app.connectors_main import component_health

    clock = _ClockShim()
    store = PgResumeClaimStore(logging.getLogger("skew"), FakePg(0.0).client(0), 3)
    with patch.object(rc, "time", clock), caplog.at_level(logging.ERROR):
        store._sent_ms = clock.now * 1000
        store._observe(int(clock.now * 1000 + skew * 1000))  # the store's clock reads ``skew`` s ahead of this pod's
    assert store.clock_offset_ms == int(skew * 1000)
    assert bool([r for r in caplog.records if "boot_resume.clock_skew" in r.getMessage()]) is alarm
    assert rc.STATUS.skewed() is alarm
    rc.publish_status_metrics()
    health = component_health().get("boot_resume")
    if alarm:
        assert health["state"] == "degraded" and health["reason"].startswith("clock_skew") and f"{int(abs(skew))} s" in health["reason"]
    else:
        assert health is None
    with patch.object(rc, "time", clock):  # a later measure that is back inside the envelope clears it
        store._observe(int(clock.now * 1000))
    assert rc.STATUS.skewed() is False
    assert component_health().get("boot_resume") is None


def test_the_alarm_is_not_relative_two_pods_inside_the_envelope_do_not_alarm() -> None:
    """The alarm is each pod's own measure against the store: pods at -299 s and +299 s (597 s apart) are each inside it. Their start
    stamps are still ordered (the allowance for two pods inside the envelope is 600 s)."""
    assert rc.CLOCK_ENVELOPE_SECONDS == 300
    assert 2 * rc.CLOCK_ENVELOPE_SECONDS <= rc.UNKNOWN_START_SKEW_SECONDS


@pytest.mark.parametrize(("offset_s", "rel", "visible"), [(400, -900, True), (0, -900, False), (-400, -300, False), (-400, 0, True)])
def test_a_pod_clock_start_is_read_on_this_pods_own_view_of_the_stores_clock(offset_s, rel, visible) -> None:
    """The reader moves the writer's pod-clock time by its own measured offset (store minus this pod) before it allows the skew."""
    claim = _claim_at()
    claim.store.clock_offset_ms = offset_s * 1000
    assert claim._start_visible(OWED_ALWAYS, 0, _view(rel)) is visible


@pytest.mark.parametrize("status", ["SYNCING", "FULL_SYNCING", "QUEUED"])
def test_a_takeover_sees_only_a_queued_row_as_the_start_behind_a_pod_clock_start(status) -> None:
    """A start on a pod clock says nothing of when: the drain holding the row queued is the start the lapsed holder was after, a live run is
    not (an always-owed connector's catch-up is recorded on it, ``test_takeover_over_a_live_pod_clock_run.py``)."""
    claim = _claim_at()
    assert claim._start_visible(OWED_ALWAYS, 0, _view(-86400, status=status)) is (status == "QUEUED")
    assert claim._start_visible(OWED_ALWAYS, 0, _view(-86400)) is False


# --- heartbeats written from a pod clock are marked, and judged by observation on the store's clock (no pod's clock decides) --------------------
def test_a_heartbeat_is_marked_with_the_clock_it_is_on() -> None:
    rc.expect_store()
    assert rc.heartbeat_fields() == {"syncHeartbeatClock": "pod"}
    rc.store_decided()
    assert rc.heartbeat_fields() == {"syncHeartbeatClock": "store", "syncHeartbeatSeen": None, "syncHeartbeatSeenAt": None}


async def test_the_runs_heartbeat_write_carries_the_clock_mark() -> None:
    from app.connectors.core.sync.sync_runner import _touch_while_running

    graph = _Graph({"c1": {"orgId": "o1", "status": "SYNCING", "lastSyncStartedAtTimestamp": 7}})
    done = asyncio.Event()
    rc.expect_store()
    with patch("app.connectors.core.sync.sync_runner.SYNC_HEARTBEAT_SECONDS", 0.01):
        task = asyncio.get_running_loop().create_task(_touch_while_running(graph, "c1", 7, "SYNCING", done, lambda: None, LOG))
        await asyncio.sleep(0.05)
        assert graph.rows["c1"]["syncHeartbeatClock"] == "pod", "written before the store's clock is known"
        rc.store_decided()
        await asyncio.sleep(0.05)
        assert graph.rows["c1"]["syncHeartbeatClock"] == "store" and graph.rows["c1"]["syncHeartbeatSeen"] is None, "the next beat is on the store's clock and clears the note"
        done.set()
        await task


def test_a_pod_clock_heartbeat_is_dead_only_by_a_note_a_whole_stale_window_old_on_the_store_clock() -> None:
    from app.connectors.core.sync.sync_runner import (
        stale_sync_after_ms,
        sync_progress_is_stale,
    )

    stale = stale_sync_after_ms()
    base = {"status": "SYNCING", "updatedAtTimestamp": 5, "syncHeartbeatClock": "pod"}
    now = 10_000_000_000
    assert not sync_progress_is_stale(base, now), "a heartbeat on a pod clock is not read by its timestamp, however old it looks"
    assert not sync_progress_is_stale({**base, "syncHeartbeatSeen": 5, "syncHeartbeatSeenAt": now - stale + 1}, now)
    assert sync_progress_is_stale({**base, "syncHeartbeatSeen": 5, "syncHeartbeatSeenAt": now - stale - 1}, now)
    assert not sync_progress_is_stale({**base, "syncHeartbeatSeen": 4, "syncHeartbeatSeenAt": now - stale - 1}, now), "the heartbeat moved since the note"
    assert sync_progress_is_stale({**base, "syncHeartbeatClock": "store"}, now), "a store-clock heartbeat is read by its timestamp"
    assert sync_progress_is_stale({"status": "SYNCING", "updatedAtTimestamp": 5}, now), "a row written before the mark existed is read as before"


async def test_a_reader_notes_a_pod_clock_heartbeat_on_the_row_once_and_only_while_the_row_still_shows_it() -> None:
    from app.connectors.core.sync.sync_runner import observe_pod_heartbeat

    graph = _Graph({"c1": {"orgId": "o1", "status": "SYNCING", "updatedAtTimestamp": 5, "syncHeartbeatClock": "pod"}})
    doc = await graph.get_document("c1", "apps")
    assert await observe_pod_heartbeat(graph, "c1", doc, 1000) is True
    assert graph.rows["c1"]["syncHeartbeatSeen"] == 5 and graph.rows["c1"]["syncHeartbeatSeenAt"] == 1000
    assert await observe_pod_heartbeat(graph, "c1", await graph.get_document("c1", "apps"), 2000) is False, "the first note stands"
    graph.rows["c1"]["updatedAtTimestamp"] = 9  # the run beat since
    assert await observe_pod_heartbeat(graph, "c1", doc, 3000) is False, "a stale read does not note a heartbeat that has moved"
    assert await observe_pod_heartbeat(graph, "c1", {**doc, "syncHeartbeatClock": "store"}, 3000) is False


@pytest.mark.parametrize("age_s", [10, 1800, 86400, -86400])
def test_a_running_row_with_a_pod_clock_heartbeat_and_no_lease_answer_is_alive_whatever_its_timestamp_says(age_s) -> None:
    """Never begin a licence on it: fail closed."""
    assert _decide(OWED_ALWAYS, -300, status="SYNCING", leased=None, heartbeat_age_s=age_s, heartbeat_pod=True) == []
    assert _decide(0, -300, status="FULL_SYNCING", leased=None, heartbeat_age_s=age_s, heartbeat_pod=True) == []


def test_a_pod_clock_heartbeat_noted_a_stale_window_ago_and_not_moved_is_a_dead_run_and_is_resumed() -> None:
    from app.connectors.core.sync.sync_runner import stale_sync_after_ms

    stale_s = stale_sync_after_ms() / 1000
    assert len(_decide(OWED_ALWAYS, -300, status="SYNCING", leased=None, heartbeat_pod=True, hb_seen_age_s=stale_s + 60)) == 1
    assert _decide(OWED_ALWAYS, -300, status="SYNCING", leased=None, heartbeat_pod=True, hb_seen_age_s=stale_s - 60) == []
    assert len(_decide(OWED_ALWAYS, -300, status="SYNCING", leased=False, heartbeat_pod=True)) == 1, "a lapsed lease is still the word for a dead run"
    assert _decide(OWED_ALWAYS, -300, status="SYNCING", leased=True, heartbeat_pod=True, hb_seen_age_s=stale_s + 60) == [], "a held lease is alive"


# --- locked-only rows (a stuck prep lock with no running status) follow the same rule: skipped while a run is alive here, reset otherwise -----
async def test_a_locked_row_of_a_run_alive_in_this_process_is_left_and_one_that_is_not_is_reset() -> None:
    async def locked(graph, coordinator):
        graph.rows["lk-alive"] = {"orgId": "o1", "status": "IDLE", "isLocked": True}
        graph.rows["lk-dead"] = {"orgId": "o1", "status": "IDLE", "isLocked": True}
        await coordinator.begin("lk-alive")  # a licensed full sync in its prep: the lease is held, the row is locked

    graph = await _deferred(locked)
    assert [p["id"] for p in graph.written if p.get("isLocked") is False] == ["crashed", "lk-dead"]
