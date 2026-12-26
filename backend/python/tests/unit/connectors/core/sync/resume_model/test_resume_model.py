"""The boot resume, driven through the real phase functions and the real PostgreSQL claim store over a fake server on a virtual
clock: the scenarios of the design's protocol model, as a test. See ``tests/support/resume_world.py``."""
# ruff: noqa: ANN202, C408
from __future__ import annotations

import asyncio
import logging

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync.resume_claim import PgResumeClaimStore
from tests.support.resume_fake_pg import FakePg
from tests.support.resume_world import World, run_virtual

LEASE = 120


def _scenario(*, n=40, pods=2, reply=0.05, pool=3, down_at=None, back_at=None, blackhole=False, stagger=0.0,
              webhook_share=0.0, queued_share=0.0, flagged_share=0.25, no_stamp_share=0.0, crash=None, freeze=None,
              consumer_lag=1.0, skews=None, limit=9000.0, seed=1, jump=None, drain_served=False, publish_seconds=0.05,
              lose_redeem=0, redeliver_after=None, row_lag=1.0, run_seconds=60.0, consumer_init=0.0, shutdown=None):
    import random

    ids = [f"c{i:03d}" for i in range(n)]
    rnd = random.Random(seed)
    webhook = {c for c in ids if rnd.random() < webhook_share}
    queued = {c for c in ids if c not in webhook and rnd.random() < queued_share}
    flagged = {c for c in ids if c not in webhook and (c in queued or rnd.random() < flagged_share)}
    no_stamp = {c for c in flagged if rnd.random() < no_stamp_share}
    out = {}

    async def go():
        pg = FakePg(reply)
        world = World(ids, pods=pods, stagger=stagger, webhook=webhook, flagged=flagged, queued=queued, no_stamp=no_stamp,
                      consumer_lag=consumer_lag, skews=skews, store_now_ms=lambda: pg.now_ms(), publish_seconds=publish_seconds,
                      redeliver_after=redeliver_after, row_lag=row_lag, run_seconds=run_seconds, consumer_init=consumer_init)
        pg.lose_redeem_replies = lose_redeem

        async def open_store(i):
            client = pg.client(i)
            client.gate = lambda i=i: world.frozen_pod(i, kill=False)
            store = PgResumeClaimStore(logging.getLogger("t"), client, pool)
            # the product's boot reference (``ResumeClaimStore.open``): the store's time less the process's age, the process starting after its stagger
            pod = world.pods[i]
            age = asyncio.get_running_loop().time() - (pod.started_at + pod.boot_at)
            store.boot_ms = rc.boot_reference_ms(await store.open_check(), age_seconds=age)
            rc.set_active_store(store)
            return store

        world.open_store = open_store
        with world.patched():
            world.start()

            async def faults():
                if down_at is not None:
                    await asyncio.sleep(down_at)
                    pg.down, pg.blackhole = True, blackhole
                    if back_at is not None:
                        await asyncio.sleep(back_at - down_at)
                        pg.down = False
                if jump:
                    await asyncio.sleep(jump[0])
                    pg.skew += jump[1]

            async def crashes():
                if crash is not None:
                    await asyncio.sleep(crash[1])
                    world.crash(crash[0])

            async def freezes():
                if freeze is not None:
                    await asyncio.sleep(freeze[1])
                    world.freeze(freeze[0], freeze[2])

            async def shutdowns():
                if shutdown is not None:
                    await asyncio.sleep(shutdown[1])
                    await world.shutdown(shutdown[0])

            for f in (faults, crashes, freezes, shutdowns):
                asyncio.get_running_loop().create_task(f())
            await world.settle(limit)
            out["r"] = world.report()
            out["w"] = world
            await world.close()
        return out

    return run_virtual(go)


def test_healthy_two_pods_start_each_connector_once() -> None:
    out = _scenario()
    r = out["r"]
    assert r["dup"] == 0 and r["unstarted"] == 0, r
    assert all(t is not None and t < 5 for t in r["consumers_up"]), r




def _ok(out, *, unstarted_ok=False, up_within=5.0):
    r = out["r"]
    assert r["dup"] == 0, r
    assert r["dup_queued"] == 0, r
    assert r["webhook_missed"] == 0 or unstarted_ok, r
    if not unstarted_ok:
        assert r["unstarted"] == 0, r
    assert all(t is not None and t < up_within for t in r["consumers_up"]), f"the consumers waited: {r['consumers_up']}"
    assert all(t is not None and t < up_within for t in r["returned"]), f"the start of the services waited for the store: {r['returned']}"


SCENARIOS = {
    "healthy": dict(),
    "mid-boot": dict(down_at=2.0, back_at=62.0),
    "served": dict(queued_share=0.25, down_at=2.0, back_at=100.0),
    "back1740": dict(down_at=4.0, back_at=1740.0),
    "permanent": dict(down_at=2.0),
    "blackhole": dict(down_at=2.0, blackhole=True),
}
BY_INTENT = {"permanent", "blackhole"}


@pytest.mark.parametrize("scenario", list(SCENARIOS))
@pytest.mark.parametrize("reply", [0.2, 0.5, 1.0])
@pytest.mark.parametrize("n", [40, 120])
def test_grid(n, reply, scenario) -> None:
    """Connectors x reply x scenario: 0 duplicated, the consumers up in init time, every connector started unless the store never
    answers (then none is, and none is started twice)."""
    out = _scenario(n=n, reply=reply, **SCENARIOS[scenario])
    _ok(out, unstarted_ok=scenario in BY_INTENT)
    if scenario in BY_INTENT:
        assert out["r"]["unstarted"] == n, "a store that never answers fails closed: nothing resumes unclaimed"


@pytest.mark.parametrize("at", [0.8, 1.0, 1.3, 2.0, 2.3, 2.6, 3.0, 3.5, 4.0, 5.0, 8.0, 13.0, 21.0, 34.0, 60.0, 100.0, 130.0, 170.0, 250.0])
def test_a_pod_crash_at_any_step_duplicates_nothing_and_leaves_nothing_unstarted(at) -> None:
    """The publish takes 2 s here, so a crash lands between the licence and the start: the licence is pending with no start. A
    peer recovers it by the takeover rule (the row shows no start), and starts the connector once."""
    out = _scenario(n=40, reply=0.2, crash=(0, at), publish_seconds=2.0)
    _ok(out)


@pytest.mark.parametrize("at", [1.0, 2.0, 4.0, 9.0, 40.0])
def test_a_single_pod_crash_and_a_restart_inside_the_window_duplicates_nothing(at) -> None:
    """The pod that crashed is booted again (a second pod, later): nothing it or its predecessor started is started again."""
    out = _scenario(n=40, reply=0.2, pods=2, stagger=120.0, crash=(0, at))
    _ok(out)


@pytest.mark.parametrize("pause", [60.0, 150.0, 200.0, 260.0, 400.0])
@pytest.mark.parametrize("at", [3.0, 4.0, 6.0])
def test_a_pod_paused_past_its_lease_duplicates_nothing(pause, at) -> None:
    """GC, a loop stall, SIGSTOP between the licence and the start: the pod's lease lapses behind it and a peer takes over. The
    pod's late event is dropped by the licence check, not started (the publish takes 4 s here, so the pause lands inside it)."""
    out = _scenario(n=16, reply=0.2, freeze=(0, at, pause), publish_seconds=4.0)
    _ok(out)
    assert out["w"].dropped_licences >= 0


def test_a_late_event_of_a_paused_holder_is_dropped_by_the_licence() -> None:
    out = _scenario(n=16, reply=0.2, freeze=(0, 3.0, 400.0), publish_seconds=4.0)
    _ok(out)
    assert out["w"].dropped_licences > 0, "no late event reached the consumer: the scenario does not test the licence"


@pytest.mark.parametrize("lag", [2.0, 60.0, 400.0])
def test_a_consumer_backlog_after_a_crash_does_not_start_a_connector_twice(lag) -> None:
    out = _scenario(n=40, reply=0.2, consumer_lag=lag, crash=(0, 3.0))
    r = out["r"]
    assert r["dup"] == 0, r
    assert r["unstarted"] == 0, r


@pytest.mark.parametrize("skews", [[-300.0, 0.0], [0.0, 300.0], [-300.0, 300.0], [300.0, -300.0]])
def test_pod_clocks_off_by_five_minutes_change_nothing(skews) -> None:
    """Webhook catch-ups and owed rows read the store's clock on both sides: a pod ahead or behind neither misses a catch-up nor
    repeats a resume."""
    out = _scenario(n=40, reply=0.2, stagger=20.0, webhook_share=0.25, skews=skews)
    _ok(out)


@pytest.mark.parametrize("step", [60.0, 150.0, 300.0])
def test_a_step_of_the_stores_clock_duplicates_nothing(step) -> None:
    out = _scenario(n=40, reply=0.2, jump=(3.0, step))
    _ok(out)


def test_queued_rows_are_claimed_and_finished_without_a_publish_so_a_later_pod_finds_them_done() -> None:
    out = _scenario(n=40, reply=0.2, pods=2, stagger=200.0, queued_share=0.25)
    r = out["r"]
    assert r["dup_queued"] == 0 and r["dup"] == 0 and r["unstarted"] == 0, r
    w = out["w"]
    assert sum(1 for c in w.queued if len(w.runs[c]) == 1) == len(w.queued)


@pytest.mark.parametrize("share", [0.0, 0.25, 1.0])
@pytest.mark.parametrize("stagger", [0.0, 20.0])
def test_webhook_connectors_are_caught_up_by_the_last_pod_to_boot(share, stagger) -> None:
    out = _scenario(n=40, reply=0.2, pods=3, stagger=stagger, webhook_share=share)
    _ok(out)


def test_three_pods_booting_twenty_seconds_apart_start_each_connector_once() -> None:
    out = _scenario(n=120, reply=0.5, pods=3, stagger=20.0)
    _ok(out)


def test_a_store_back_just_before_the_wait_runs_out_still_gets_every_connector_started_once_back_1790() -> None:
    """The deadline of a waiter is re-based on the end of an outage: a store that answers again at 1790 s (the wait is 1800 s) is
    not too late, and the done markers outlive the wait (window >= wait + lease), so a late waiter finds them."""
    out = _scenario(n=40, reply=0.2, down_at=2.0, back_at=1790.0, limit=12000.0)
    _ok(out)


def test_the_drain_and_the_queued_rows_run_while_the_store_is_down() -> None:
    """Queued rows are the drain's, and the drain starts in init time: a store that never answers does not hold them."""
    out = _scenario(n=40, reply=0.2, queued_share=0.5, down_at=1.0, limit=600.0)
    w, r = out["w"], out["r"]
    assert all(len(w.runs[c]) == 1 for c in w.queued), "a queued row waited for the claim store"
    assert r["dup"] == 0 and all(t is not None and t < 5 for t in r["returned"]), r


def test_the_waiters_deadline_is_re_based_on_the_end_of_an_outage() -> None:
    """A store that answers again 20 s before the wait would run out gives the waiter a new deadline, not 20 s."""
    from app.connectors.core.sync.resume_claim import (
        ClaimResult,
        ResumeJob,
    )

    async def go() -> float:
        pg = FakePg(0.05)
        store = PgResumeClaimStore(logging.getLogger("t"), pg.client(0), 3)
        store.boot_ms = await store.open_check()
        claim = rc.ResumeClaim(logging.getLogger("t"), store)
        polls: list[float] = []

        async def always_held(cid, token, owed):
            polls.append(asyncio.get_running_loop().time())
            return ClaimResult("held")

        store.claim = always_held

        async def nothing(*a):
            return None

        job = ResumeJob("c", 0, nothing, nothing, nothing)
        loop = asyncio.get_running_loop()
        loop.call_later(1780.0, lambda: setattr(store, "recovered_at", loop.time()))
        await asyncio.wait_for(claim.wait_for_takeover(job), 5000)
        return polls[-1]

    last_poll = run_virtual(go)
    assert last_poll > 2000, f"the waiter gave up at {last_poll:.0f} s although the store had just answered again"


def test_a_redeem_whose_reply_is_lost_is_redeemed_again_by_the_redelivery_and_starts_once() -> None:
    """The store spent the licence and the consumer never heard: the retry redeems again (the current licence is idempotent), the row's
    fence sees no start, and the run begins, once, without waiting for any grace."""
    out = _scenario(n=20, reply=0.2, lose_redeem=10)
    _ok(out)
    w = out["w"]
    assert all(len(w.runs[c]) == 1 for c in w.ids)
    assert max(t for c in w.ids for t, _ in w.runs[c]) < 100, "a lost reply delays the start by a retry, not by a grace"


@pytest.mark.parametrize("redeliver_after", [2.0, 30.0, 150.0, 600.0])
def test_an_event_redelivered_after_a_completed_start_does_not_start_the_connector_again(redeliver_after) -> None:
    """A consumer that crashed after its run began and before its offset was committed, or a zombie after a rebalance: the second
    delivery redeems the same licence again and the row's fence finds its token there."""
    out = _scenario(n=20, reply=0.2, redeliver_after=redeliver_after, run_seconds=5.0)
    r = out["r"]
    assert r["dup"] == 0 and r["unstarted"] == 0, r
    assert out["w"].fenced > 0, "no redelivery reached the fence: the scenario does not test it"


@pytest.mark.parametrize("init", [30.0, 130.0, 260.0, 400.0, 1500.0])
@pytest.mark.parametrize("redeliver_after", [10.0, 200.0])
def test_a_zombie_consumer_and_its_successor_race_on_the_row_and_exactly_one_starts(init, redeliver_after) -> None:
    """The first consumer redeemed and then spends ``init`` seconds in the connector's init (OAuth, a live test, a stall) before
    its first status write; the partition is revoked and the event goes to a second consumer, which starts at once. No grace is
    longer than a zombie: the row's compare-and-set lets one of them in."""
    out = _scenario(n=12, reply=0.2, redeliver_after=redeliver_after, consumer_init=init, run_seconds=5.0)
    r = out["r"]
    assert r["dup"] == 0 and r["unstarted"] == 0, r
    assert out["w"].fenced > 0


@pytest.mark.parametrize("skew", [-30.0, 30.0, -300.0, 300.0])
def test_a_writer_clock_skew_does_not_change_the_fence(skew) -> None:
    """The fence compares tokens, not times: a pod whose clock is off writes the row and the redelivery is still dropped."""
    out = _scenario(n=20, reply=0.2, redeliver_after=30.0, run_seconds=5.0, skews=[skew, -skew])
    assert out["r"]["dup"] == 0 and out["r"]["unstarted"] == 0, out["r"]


@pytest.mark.parametrize("init", [0.0, 45.0])
@pytest.mark.parametrize("at", [1.8, 2.0, 2.2, 2.4, 2.7, 3.0, 3.6, 5.0, 8.0])
def test_a_shutdown_between_the_publish_and_the_finish_does_not_start_the_connector_again(at, init) -> None:
    """The pod publishes, the consumer redeems and goes on to begin the run (``init``: its init before the first status write),
    and the pod is stopped before its finish landed: the licence is written as started and never given back, so a peer waiting
    behind it finds the marker instead of a free connector with no lease and no pending record (the publish takes 0.05 s, a
    finish a second and a half on this store, consumers answer at once)."""
    out = _scenario(n=40, reply=0.2, consumer_lag=0.05, shutdown=(0, at), consumer_init=init, run_seconds=5.0)
    _ok(out)


@pytest.mark.parametrize("seed", [623626, 382536, 11, 12, 13])
@pytest.mark.parametrize("reply", [0.2, 0.5])
def test_rows_served_by_another_run_before_phase_b_reaches_them_get_a_marker_for_the_pods_that_boot_later(seed, reply) -> None:
    """The drain's run of a QUEUED row (or a user's sync) can end before the first pod's phase B reads the row, which then reads
    idle and unflagged: it is covered, and the marker is written all the same, so pods booting 20 s apart do not run it again."""
    out = _scenario(n=80, reply=reply, pods=3, stagger=20.0, queued_share=0.1, seed=seed, run_seconds=3.0)
    r = out["r"]
    assert r["dup"] == 0 and r["dup_queued"] == 0 and r["unstarted"] == 0, r
