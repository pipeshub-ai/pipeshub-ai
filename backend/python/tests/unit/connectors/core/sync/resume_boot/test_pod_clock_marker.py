"""The pod-clock start mark through the real boot tier (the product's boot functions, start writers and sweep; only the store, the clocks
and the coordinator are the model's).

A start written before a pod knew the store's clock carries ``syncStartClock: pod``. The mark means "do not order by this timestamp"; it
covers a connector for the skew the contract allows and no longer, and the writer's correction is retried. The sweep is the
product's, over the World's rows."""
# ruff: noqa: ANN202
from __future__ import annotations

import asyncio
import logging

import pytest

from app.connectors.core.sync.resume_claim import PgResumeClaimStore
from tests.support.resume_fake_pg import FakePg
from tests.support.resume_world import World, run_virtual

LOG = logging.getLogger("pod_clock_marker")


def _world(*, n=20, pods=2, skews=None, open_after=None, reply=0.3, stagger=0.0, kind="queued", limit=9000.0, crash=None,
           users=None, stamp_write_gap=0.0, run_seconds=5.0, local_coordinator=False, restamp=None, snap_at=None, setup=None, leases_unreadable=False):
    ids = [f"c{i:03d}" for i in range(n)]
    always = kind in ("queued", "webhook")

    marks: dict = {}

    async def go():
        pg = FakePg(reply)
        world = World(ids, pods=pods, stagger=stagger, flagged=set(ids) if always else set(), queued=set(ids) if always else set(),
                      no_stamp=set(ids) if always else set(), webhook=set(ids) if kind == "webhook" else set(),
                      store_now_ms=lambda: pg.now_ms(), run_seconds=run_seconds, skews=skews, stamp_pod=0, real_open=True,
                      local_coordinator=local_coordinator, stamp_write_gap=stamp_write_gap)

        async def open_store(i):
            await asyncio.sleep((open_after or [0.0] * pods)[i])
            return PgResumeClaimStore(LOG, pg.client(i), 3)

        world.open_store = open_store
        world.leases_unreadable = leases_unreadable
        if setup is not None:
            world.make_rows()
            setup(world, pg)
            world.make_rows = lambda: None
        with world.patched():
            world.start()
            loop = asyncio.get_running_loop()
            for i, at in (crash or {}).items():
                loop.call_later(at, world.crash, i)
            for at, pod in (restamp or {}).items():
                loop.call_later(at, setattr, world, "stamp_pod", pod)  # later user runs happen on that (live) pod
            for cid, at in (users or {}).items():
                loop.call_later(at, lambda c=cid: world.publish(c, "user", None, -1))
            snap: dict = {}
            if snap_at is not None:
                loop.call_later(snap_at, lambda: snap.update({c: dict(world.rows[c]) for c in ids}))
            await world.settle(limit)
            marks.update(snap)
            rows = {c: dict(world.rows[c]) for c in ids}
            out = {c: list(world.runs[c]) for c in ids}, world.report(), rows, list(world.stale_resets)
            await world.close()
        return out

    out = run_virtual(go)
    return (*out, marks)


def _twice(runs):
    return {c: r for c, r in runs.items() if len(r) > 1}


def _only_sequential(runs, run_seconds):
    """Runs twice only as the catch-up a live run owes: the second starts after the first ended, never beside it (and at most once)."""
    return {c: r for c, r in runs.items() if len(r) > 2 or (len(r) == 2 and r[1][0] < r[0][0] + run_seconds - 1.0)}


# --- a peer reads another pod's pod-clock start (the mark and the skew allowance keep it from running twice) ------------------------------
@pytest.mark.parametrize("kind", ["queued", "webhook"])
@pytest.mark.parametrize("reply", [0.3, 1.0])
@pytest.mark.parametrize("opens", [(25.0, 20.0), (20.0, 25.0), (65.0, 60.0), (6.0, 1.0)])
@pytest.mark.parametrize("skew", [-300.0, 300.0])
def test_a_peer_reading_another_pods_drain_stamp_at_300s_skew_runs_nothing_twice(skew, opens, reply, kind) -> None:
    """Nothing runs beside itself; a run still alive at the peer's boot owes one catch-up, run after it (never a second run before it ends)."""
    runs, rep, *_ = _world(pods=2, skews=[skew, 0.0], open_after=list(opens), reply=reply, stagger=1.0, kind=kind)
    assert not _only_sequential(runs, 5.0), f"rows ran beside themselves: {list(_only_sequential(runs, 5.0).items())[:2]}"
    assert rep["unstarted"] == 0


# --- a pod mark that is never corrected stops covering ------------------------------------------------------------------------------
@pytest.mark.parametrize("skew", [0.0, -300.0, 300.0])
def test_webhook_rows_stamped_by_a_pod_that_died_before_its_store_opened_are_caught_up_by_a_boot_an_hour_later(skew) -> None:
    """Pod 0's store never opens in its life; its drain runs the webhook rows on its own clock (``syncStartClock: pod``); it is killed at
    600 s. Pod 1 boots an hour later with the store up: webhook connectors are always owed, so it must run each once."""
    runs, rep, rows, _, marks = _world(pods=2, skews=[skew, 0.0], open_after=[10**6, 0.0], stagger=3600.0, kind="webhook", crash={0: 600.0}, snap_at=3000.0)
    assert {r.get("syncStartClock") for r in marks.values()} == {"pod"}, "the scenario leaves the mark on the rows until the later boot"
    assert rep["webhook_missed"] == 0, f"{rep['webhook_missed']} webhook connectors not caught up an hour later"
    assert not _twice(runs) or all(len(r) == 2 for r in _twice(runs).values())


def test_plain_rows_a_user_ran_on_a_pod_clock_long_ago_are_resumed_by_a_boot_two_hours_later() -> None:
    """Nothing owed, last run two hours before the boot (outside the marker window): the boot resumes it, mark or not."""
    users = {f"c{i:03d}": 3.0 for i in range(20)}
    runs, rep, rows, _, marks = _world(pods=2, skews=[0.0, 0.0], open_after=[10**6, 0.0], stagger=7200.0, kind="plain", crash={0: 600.0}, users=users, snap_at=3000.0)
    assert {r.get("syncStartClock") for r in marks.values()} == {"pod"}
    resumed = sum(1 for r in runs.values() if any(t >= 7200 for t, _ in r))
    assert resumed == 20, f"{20 - resumed} of 20 connectors whose last run was 2 h ago were not resumed"


def test_the_control_plain_rows_with_a_store_clock_start_are_resumed_by_a_boot_two_hours_later() -> None:
    users = {f"c{i:03d}": 3.0 for i in range(20)}
    runs, *_ = _world(pods=2, skews=[0.0, 0.0], open_after=[0.0, 0.0], stagger=7200.0, kind="plain", crash={0: 600.0}, users=users)
    assert sum(1 for r in runs.values() if any(t >= 7200 for t, _ in r)) == 20


@pytest.mark.parametrize("gap", [70.0, 90.0])
def test_a_start_write_that_lands_after_the_first_correction_is_corrected_later_and_does_not_hide_the_catch_up(gap) -> None:
    """One pod alive throughout: its store opens at 60 s, the drain's start writes land at ~gap s (after phase B's first correction ran).
    The correction is retried and lands (the row's mark becomes ``store``, with the start it is for); a pod booting an hour later
    catches the webhook rows up."""
    runs, rep, rows, _, _m = _world(pods=2, skews=[0.0, 0.0], open_after=[60.0, 0.0], stagger=3600.0, kind="webhook", stamp_write_gap=gap, snap_at=3000.0)
    assert rep["webhook_missed"] == 0
    assert {r.get("syncStartClock") for r in _m.values()} == {"store"}, "the retried correction wrote the store-clock time"
    assert all(r["syncStartedAtStoreFor"] == r["lastSyncStartedAtTimestamp"] and r["syncStartedAtStore"] for r in _m.values())


def test_a_later_store_clock_run_clears_the_mark() -> None:
    users = {f"c{i:03d}": 4000.0 for i in range(20)}
    runs, rep, rows, _, _m = _world(pods=3, skews=[0.0, 0.0, 0.0], open_after=[10**6, 0.0, 0.0], stagger=3600.0, kind="webhook", crash={0: 600.0},
                                users=users, restamp={3990.0: 1}, limit=12000.0)
    assert rep["webhook_missed"] == 0
    assert {r.get("syncStartClock") for r in rows.values()} == {"store"}


# --- the product's sweep over the World's rows -------------------------------------------------------------------------
@pytest.mark.parametrize("open_after", [6.0, 30.0, 90.0])
@pytest.mark.parametrize("kind", ["queued", "flagged_idle"])
def test_a_single_replica_with_a_late_store_resets_none_of_the_runs_it_started(open_after, kind) -> None:
    """One pod, OSS's coordinator (no liveness), the store late: the sweep (the product's body, deferred behind the store) must leave the
    drain's runs, which hold their leases here, and each row runs once."""
    from unittest.mock import patch

    ids = [f"c{i:03d}" for i in range(12)]

    async def go():
        pg = FakePg(0.1)
        world = World(ids, pods=1, flagged=set(ids), queued=set(ids) if kind == "queued" else set(), no_stamp=set(),
                      store_now_ms=lambda: pg.now_ms(), run_seconds=120.0, stamp_pod=0, real_open=True, local_coordinator=True)

        async def open_store(i):
            await asyncio.sleep(open_after)
            return PgResumeClaimStore(LOG, pg.client(i), 3)

        world.open_store = open_store
        with world.patched(), patch("app.connectors_main.max_connector_workers", return_value=1), \
                patch("app.connectors_main.sync_executor_enabled", return_value=False):
            world.start()
            await world.settle(3000.0)
            out = {c: list(world.runs[c]) for c in ids}, world.report(), list(world.stale_resets), list(world.sweeps)
            await world.close()
        return out

    runs, rep, resets, sweeps = run_virtual(go)
    assert sweeps, "the product's sweep ran"
    assert not resets, f"the deferred sweep reset {len(resets)} runs this process started: {resets[:3]}"
    assert not _twice(runs) and rep["unstarted"] == 0


def test_a_dead_syncing_row_is_reset_by_the_sweep_on_a_single_replica() -> None:
    """A row the previous process left SYNCING (no run, no lease here) is reset by the product's sweep, and its connector, owed a resume,
    runs once."""
    from unittest.mock import patch

    ids = [f"c{i:03d}" for i in range(6)]

    async def go():
        pg = FakePg(0.1)
        world = World(ids, pods=1, flagged=set(), store_now_ms=lambda: pg.now_ms(), run_seconds=30.0, stamp_pod=0, real_open=True,
                      local_coordinator=True)

        async def open_store(i):
            await asyncio.sleep(2.0)
            return PgResumeClaimStore(LOG, pg.client(i), 3)

        world.open_store = open_store
        world.make_rows()
        now = pg.now_ms()
        for c in ids:
            world.rows[c].update(status="SYNCING", updatedAtTimestamp=now - 60_000, lastSyncStartedAtTimestamp=now - 600_000)
        world.make_rows = lambda: None
        with world.patched(), patch("app.connectors_main.max_connector_workers", return_value=1), \
                patch("app.connectors_main.sync_executor_enabled", return_value=False):
            world.start()
            await world.settle(3000.0)
            out = {c: list(world.runs[c]) for c in ids}, world.report(), sorted(world.stale_resets)
            await world.close()
        return out

    runs, rep, resets = run_virtual(go)
    assert resets == ids, "every dead SYNCING row was reset"
    assert not _twice(runs)


# --- a pod clock off by more than the allowed skew: a delay or a skipped catch-up, with one stated residual -------------------------------------
_BOUND = pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "the stated bound: a FINISHED run of an always-owed connector, stamped on a pod clock more than 600 s behind the store's while the store was "
    "down, cannot be told from an old one: one extra sequential incremental catch-up, which a run still alive at the peer's boot owes too, run after it "
    "(recorded on its row; the alarm is boot_resume.clock_skew)"))


@pytest.mark.parametrize("kind", ["queued", "webhook"])
@pytest.mark.parametrize("opens", [(25.0, 20.0), (6.0, 1.0)])
@pytest.mark.parametrize("skew", [900.0, 86400.0, -900.0, -86400.0])
def test_a_peer_reading_a_drain_stamp_from_a_clock_far_off_runs_nothing_twice(skew, opens, kind) -> None:
    runs, rep, *_ = _world(pods=2, skews=[skew, 0.0], open_after=list(opens), reply=0.3, stagger=1.0, kind=kind)
    assert not _only_sequential(runs, 5.0), f"rows ran beside themselves: {list(_only_sequential(runs, 5.0).items())[:2]}"
    assert rep["unstarted"] == 0


def test_the_residual_is_one_sequential_incremental_run_of_a_row_whose_earlier_run_had_finished() -> None:
    """The residual duplicate (the cells above) is never concurrent: the second run starts after the first finished (a live run is served by
    liveness), and never a full sync (the flags the earlier run cleared are not set again by a catch-up)."""
    runs, rep, rows, *_ = _world(pods=2, skews=[-900.0, 0.0], open_after=[25.0, 20.0], reply=0.3, stagger=1.0, kind="webhook", run_seconds=5.0)
    twice = _twice(runs)
    assert twice, "the scenario reproduces the residual"
    for cid, r in twice.items():
        (t0, _), (t1, by) = r[0], r[1]
        assert t1 >= t0 + 5.0, f"{cid}: the second run began while the first was still running"
        assert by >= 0, "the second run is a boot resume's (a pod's publish), not a back-to-back resync of a live run"
        assert not rows[cid].get("pendingFullSync")
    assert rep["unstarted"] == 0
    assert rep["live_licences"] == 0, "never a licence begun on a live row: the consumer would have started a second run beside the first"


@pytest.mark.parametrize("skew", [-900.0, -2500.0, 900.0, 86400.0, pytest.param(-86400.0, marks=_BOUND)])
def test_plain_rows_run_on_a_far_off_pod_clock_are_not_run_again_by_a_peer_within_the_window(skew) -> None:
    """Nothing owed: the marker window (32 minutes) covers a run that just finished unless the writer's clock is further behind than
    window less the skew allowance (about 22 minutes): that cell is the stated residual (one extra incremental run, as main does every boot)."""
    users = {f"c{i:03d}": 8.0 for i in range(20)}
    runs, rep, *_ = _world(pods=2, skews=[skew, 0.0], open_after=[25.0, 20.0], stagger=1.0, kind="plain", users=users)
    assert not _twice(runs)
    assert rep["unstarted"] == 0


# --- no licence is ever begun on a live run, and a dead row is resumed within the stated bound -----------------
LIVENESS = ["leases", "oss_local", "leases_unreadable"]
OPENS_TOGETHER = [25.0, 20.0]
WRITER_NEVER = [10**6, 20.0]


def _oss_replicas():
    """OSS with more than one replica: the start-up sweep judges a running row by its heartbeat (the local coordinator reports no liveness)."""
    from unittest.mock import patch

    return patch("app.connectors_main.max_connector_workers", return_value=2)


def _live(w, opens, liveness):
    with _oss_replicas():
        return _live_cell(w, opens, liveness)


def _live_cell(w, opens, liveness):
    return _world(pods=2, skews=[w, 0.0], open_after=OPENS_TOGETHER if opens == "together" else WRITER_NEVER, kind="webhook", run_seconds=900.0,
                  local_coordinator=(liveness == "oss_local"), leases_unreadable=(liveness == "leases_unreadable"), limit=3000.0)


@pytest.mark.parametrize("liveness", LIVENESS)
@pytest.mark.parametrize("opens", ["together", "never"])
@pytest.mark.parametrize("w", [-299.0, 299.0, -301.0, 301.0, -3600.0, -86400.0, 86400.0])
def test_a_live_run_is_never_given_a_second_licence_whatever_the_writers_clock_and_the_liveness_source(w, opens, liveness) -> None:
    """Runs of 900 s are alive when the peer decides (its store open at 20 s). Inside the envelope (+-300 s) and outside it: 0 licences begun
    on a row whose run is alive (a concurrent start), with leases, with OSS's coordinator (heartbeat liveness) and with unreadable leases."""
    runs, rep, *_ = _live(w, opens, liveness)
    assert rep["live_licences"] == 0, f"{rep['live_licences']} licences begun on rows whose run was alive"
    # Outside the envelope (a writer more than 600 s behind) a live run reads as older than a boot and owes one catch-up: run after it
    # (recorded on its row), never beside it.
    assert not _only_sequential(runs, 900.0), f"ran twice, not once after the other: {list(_only_sequential(runs, 900.0).items())[:2]}"


def _dead_rows(w):
    def setup(world, pg):
        now = pg.now_ms()
        for c in world.ids:
            at = now + int(w * 1000) - 60_000  # the writer's clock, a minute ago
            world.rows[c].update(status="SYNCING", pendingResync=False, lastSyncStartedAtTimestamp=at, updatedAtTimestamp=at,
                                 syncStartClock="pod", syncHeartbeatClock="pod")
    return setup


@pytest.mark.parametrize("liveness", ["oss_local", "leases_unreadable"])
@pytest.mark.parametrize("w", [-299.0, 299.0, -301.0, 301.0, -3600.0, -86400.0])
def test_a_dead_row_with_a_pod_clock_heartbeat_is_resumed_by_the_first_boot_a_stale_window_after_a_peer_noted_it(w, liveness) -> None:
    """The writer (a pod whose store never opened, its clock ``w`` s off) was killed with its run on the row. A peer that boots at 1900 s notes the
    heartbeat (it cannot judge a pod-clock heartbeat) and starts nothing; a pod that boots 31 minutes later (3800 s) finds the note a stale window old and
    the heartbeat unmoved: the run is dead, and each connector is resumed once (the stated bound: the first boot 30 minutes after a peer's note)."""
    with _oss_replicas():
        runs, rep, rows, *_ = _world(pods=3, skews=[w, 0.0, 0.0], open_after=[10**6, 0.0, 0.0], kind="webhook", stagger=1900.0, crash={0: 0.0},
                                     local_coordinator=(liveness == "oss_local"), leases_unreadable=(liveness == "leases_unreadable"),
                                     setup=_dead_rows(w), limit=9000.0)
    first = dict(runs)
    assert rep["live_licences"] == 0
    assert all(len(r) == 1 for r in first.values()), f"each dead row is resumed exactly once: {list(first.items())[:2]}"
    assert all(r[0][0] >= 3800.0 for r in first.values()), "nothing started before a stale window had passed since the note"


def _dead_rows_then_periodic_repair(w, *, at, pod=1):
    """The dead rows of ``_dead_rows``; then, ``at`` s in, one pass of the product's periodic stale repair on the live pod ``pod``. No boot
    follows it. The drain is the product's: every pass re-issues the QUEUED rows still flagged."""
    dead = _dead_rows(w)

    def setup(world, pg):
        import app.connectors.core.sync.resume_claim as rc
        import app.connectors_main as cm

        dead(world, pg)
        world.drain_repeats = True

        async def periodic():
            await asyncio.sleep(at)
            from tests.support.resume_world import _POD

            _POD.set(pod)
            rc._PROCESS_VAR.set(world.pods[pod].proc)
            await cm.repair_stale_syncs(world._graph_shared(), LOG)
            while cm._REPAIR_WAKES:
                await asyncio.gather(*list(cm._REPAIR_WAKES), return_exceptions=True)

        world.fault_task = asyncio.get_running_loop().create_task(periodic())
    return setup


@pytest.mark.parametrize("w", [-299.0, 299.0, -3600.0])
def test_a_dead_row_both_live_pods_booted_beside_is_resumed_by_the_periodic_repair_with_no_later_boot(w) -> None:
    """The writer (its store never open, its clock ``w`` s off) is killed with its run on the row; both peers boot inside the stale window
    (60 s and 120 s): they note the pod-clock heartbeat, take it as alive, and start nothing. They stay up and nothing boots again. The
    periodic repair, a stale window after the note, marks the run failed: the connector is queued and the drain resumes it, once, and no
    licence is begun on a live run. Left IDLE with ``pendingResync`` (the drain re-issues only a QUEUED row), it would wait for a boot."""
    with _oss_replicas():
        runs, rep, rows, *_ = _world(pods=3, skews=[w, 0.0, 0.0], open_after=[10**6, 0.0, 0.0], kind="webhook", stagger=60.0, crash={0: 0.0},
                                     local_coordinator=True, setup=_dead_rows_then_periodic_repair(w, at=2400.0), limit=9000.0)
    assert rep["live_licences"] == 0
    assert all(len(r) == 1 for r in runs.values()), f"each dead row is resumed exactly once: {list(runs.items())[:2]}"
    assert all(r[0][0] >= 2400.0 for r in runs.values()), "nothing started before the repair"


@pytest.mark.parametrize("w", [3600.0, 86400.0])
def test_a_dead_row_written_by_a_clock_far_ahead_is_never_resumed_twice_or_beside_a_live_run(w) -> None:
    """Outside the envelope, ahead: the pod-clock start reads as in the future, so the catch-up is delayed by the writer's skew (stated); never a
    licence on a live row and never twice."""
    with _oss_replicas():
        runs, rep, *_ = _world(pods=3, skews=[w, 0.0, 0.0], open_after=[10**6, 0.0, 0.0], kind="webhook", stagger=1900.0, crash={0: 0.0},
                               local_coordinator=True, setup=_dead_rows(w), limit=9000.0)
    assert rep["live_licences"] == 0
    assert all(len(r) <= 1 for r in runs.values())


# --- a writer far ahead: the catch-up is delayed by the writer's lead, never duplicated ---------------------------------------------------
_AHEAD = pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "the stated cost of a writer's clock more than the envelope ahead: its pod-clock start reads as in the future, so no boot catches the "
    "connector up until the store's clock has passed that start plus 600 s: a delay bounded by the writer's lead, never a second run"))


@pytest.mark.parametrize("w", [0.0, 900.0, 3600.0, pytest.param(86400.0, marks=_AHEAD)])
def test_a_webhook_catch_up_after_a_writer_far_ahead_died_is_delayed_by_its_lead(w) -> None:
    """The writer (clock ``w`` ahead) runs the drain before its store ever opens and dies at 600 s; a peer boots 2 h later. Inside the lead
    (+1 day) the catch-up waits for a boot later than the start plus the lead plus 600 s (``test_the_ahead_delay_ends_with_the_lead``)."""
    runs, rep, *_ = _world(pods=2, skews=[w, 0.0], open_after=[10**6, 0.0], stagger=7200.0, kind="webhook", crash={0: 600.0}, limit=12000.0)
    assert rep["webhook_missed"] == 0, f"{rep['webhook_missed']} webhook catch-ups missed by a boot 2 h after the run"
    assert not _twice(runs) or all(len(r) == 2 for r in _twice(runs).values())


def test_the_ahead_delay_ends_with_the_lead() -> None:
    """The bound of the delay above: a boot later than the writer's lead (a day) plus the allowance catches every connector up, once."""
    runs, rep, *_ = _world(pods=2, skews=[86400.0, 0.0], open_after=[10**6, 0.0], stagger=86400.0 + 1500.0, kind="webhook", crash={0: 600.0}, limit=200000.0)
    assert rep["webhook_missed"] == 0
    assert all(len(r) == 2 and r[1][0] >= 86400.0 for r in runs.values()), "the drain's run is the writer's; the catch-up is the later boot's, once"


@pytest.mark.parametrize("w", [0.0, pytest.param(86400.0, marks=_AHEAD)])
def test_a_dead_row_with_a_pod_clock_heartbeat_far_ahead_is_resumed_by_a_boot_after_a_stale_window(w) -> None:
    """OSS's coordinator (heartbeat liveness). The writer runs the drain (900 s runs) before its store ever opens and is killed at 300 s; a peer
    boots 40 minutes later, past the 30 minute stale window. Control (no skew): the dead rows are resumed. A day ahead: the start reads as in the future,
    so the resume waits for the writer's lead (the cell above)."""
    with _oss_replicas():
        runs, rep, *_ = _world(pods=2, skews=[w, 0.0], open_after=[10**6, 0.0], stagger=2400.0, kind="webhook", run_seconds=900.0, crash={0: 300.0},
                               local_coordinator=True, limit=6000.0)
    assert rep["webhook_missed"] == 0, f"{rep['webhook_missed']} dead rows not resumed by a boot 40 min later"


def test_the_correction_retry_is_held_by_the_container_so_that_shutdown_cancels_it() -> None:
    """The retry of the store-clock correction is a task of the container's ``resume_takeover_tasks`` (shutdown cancels that set first and
    joins it): while a start write is still in flight after the first correction, the pod holds such a task."""
    ids = [f"c{i:03d}" for i in range(3)]
    seen: dict = {}

    async def go():
        pg = FakePg(0.3)
        world = World(ids, pods=1, flagged=set(ids), queued=set(ids), no_stamp=set(ids), webhook=set(ids), store_now_ms=lambda: pg.now_ms(),
                      run_seconds=5.0, stamp_pod=0, real_open=True, stamp_write_gap=90.0)

        async def open_store(i):
            await asyncio.sleep(60.0)
            return PgResumeClaimStore(LOG, pg.client(i), 3)

        world.open_store = open_store
        with world.patched():
            world.start()
            asyncio.get_running_loop().call_later(
                75.0, lambda: seen.update(names=sorted(t.get_name() for t in world.pods[0].container.resume_takeover_tasks)))
            await world.settle(3000.0)
            await world.close()

    run_virtual(go)
    assert "pod_clock_start_correction" in seen["names"], seen
