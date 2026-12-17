"""The pod-clock start mark through the real boot tier (the product's boot functions, start writers and sweep; only the store, the clocks
and the coordinator are the model's).

A start written before a pod knew the store's clock carries ``syncStartClock: pod``. The mark means "do not order by this timestamp"; it
covers a connector for the skew the contract allows and no longer, and the writer's correction is retried (QA-79). The sweep is the
product's, over the World's rows (QA-67, QA-80)."""
# ruff: noqa: ANN202, ANN001
from __future__ import annotations

import asyncio
import logging

import pytest

from app.connectors.core.sync.resume_claim import PgResumeClaimStore
from tests.support.resume_fake_pg import FakePg
from tests.support.resume_world import World, run_virtual

LOG = logging.getLogger("pod_clock_marker")


def _world(*, n=20, pods=2, skews=None, open_after=None, reply=0.3, stagger=0.0, kind="queued", limit=9000.0, crash=None,
           users=None, stamp_write_gap=0.0, run_seconds=5.0, local_coordinator=False, restamp=None, snap_at=None):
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


# --- a peer reads another pod's pod-clock start (the mark and the skew allowance keep it from running twice) ------------------------------
@pytest.mark.parametrize("kind", ["queued", "webhook"])
@pytest.mark.parametrize("reply", [0.3, 1.0])
@pytest.mark.parametrize("opens", [(25.0, 20.0), (20.0, 25.0), (65.0, 60.0), (6.0, 1.0)])
@pytest.mark.parametrize("skew", [-300.0, 300.0])
def test_a_peer_reading_another_pods_drain_stamp_at_300s_skew_runs_nothing_twice(skew, opens, reply, kind) -> None:
    runs, rep, *_ = _world(pods=2, skews=[skew, 0.0], open_after=list(opens), reply=reply, stagger=1.0, kind=kind)
    assert not _twice(runs), f"{len(_twice(runs))} rows ran twice: {list(_twice(runs).items())[:2]}"
    assert rep["unstarted"] == 0


# --- QA-79: a pod mark that is never corrected stops covering ------------------------------------------------------------------------------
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


# --- QA-67 and QA-80 with the product's sweep over the World's rows -------------------------------------------------------------------------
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
    "down, cannot be told from an old one: one extra sequential incremental catch-up (the alarm is boot_resume.clock_skew)"))


@pytest.mark.parametrize("kind", ["queued", "webhook"])
@pytest.mark.parametrize("opens", [(25.0, 20.0), (6.0, 1.0)])
@pytest.mark.parametrize("skew", [900.0, 86400.0, -900.0, -86400.0])
def test_a_peer_reading_a_drain_stamp_from_a_clock_far_off_runs_nothing_twice(skew, opens, kind, request) -> None:
    if (skew, opens, kind) in [(-900.0, (25.0, 20.0), "webhook"), (-86400.0, (25.0, 20.0), "webhook"), (-86400.0, (25.0, 20.0), "queued")]:
        request.applymarker(_BOUND)
    runs, rep, *_ = _world(pods=2, skews=[skew, 0.0], open_after=list(opens), reply=0.3, stagger=1.0, kind=kind)
    assert not _twice(runs), f"{len(_twice(runs))} rows ran twice: {list(_twice(runs).items())[:2]}"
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


@pytest.mark.parametrize("skew", [-900.0, -2500.0, 900.0, 86400.0, pytest.param(-86400.0, marks=_BOUND)])
def test_plain_rows_run_on_a_far_off_pod_clock_are_not_run_again_by_a_peer_within_the_window(skew) -> None:
    """Nothing owed: the marker window (32 minutes) covers a run that just finished unless the writer's clock is further behind than
    window less the skew allowance (about 22 minutes): that cell is the stated residual (one extra incremental run, as main does every boot)."""
    users = {f"c{i:03d}": 8.0 for i in range(20)}
    runs, rep, *_ = _world(pods=2, skews=[skew, 0.0], open_after=[25.0, 20.0], stagger=1.0, kind="plain", users=users)
    assert not _twice(runs)
    assert rep["unstarted"] == 0
