"""Boot resume, round 13: which dead rows are resumed (and when), the covered-row marker, and the boot reference of always-owed rows.

The real phase functions and the real PostgreSQL claim store over the fake server on a virtual clock (``tests/support/resume_world.py``).
A row is rewritten before the pods boot (``rows_patch``); a run is alive while it is in ``World.running`` (it holds the sync lease)."""
# ruff: noqa: ANN202
from __future__ import annotations

import asyncio
import logging

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync.resume_claim import PgResumeClaimStore
from tests.support.resume_fake_pg import FakePg
from tests.support.resume_world import World, run_virtual

LOG = logging.getLogger("round13")


def _world_run(rows_patch: dict, *, boot_delay: float = 0.0, webhook: set | None = None, pods: int = 1, stagger: float = 0.0,
               users: dict | None = None, limit: float = 4000.0, n: int = 3, reply: float = 0.05, flagged: set | None = None,
               queued: set | None = None, no_stamp: set | None = None, alive: set | None = None, boot_reference: bool = False,
               leases_unreadable: bool = False, skew: float = 0.0, open_delay: float = 0.0, stamp_write_gap: float = 0.0,
               seen: dict | None = None):
    """Runs ``pods`` pods over ``n`` rows after the caller rewrote some of them. ``users``: id -> time a user sync is published.
    ``alive``: ids whose run is alive (holds a lease) from the start. Returns (runs per id, published per id)."""

    async def go():
        pg = FakePg(reply)
        ids = [f"c{i:03d}" for i in range(n)]
        world = World(ids, pods=pods, stagger=stagger, webhook=webhook or set(), flagged=flagged or set(), queued=queued or set(),
                      no_stamp=no_stamp or set(), store_now_ms=lambda: pg.now_ms(), run_seconds=5.0, init_seconds=0.7 + boot_delay,
                      skews=[skew] * pods, stamp_pod=0 if skew else -1, stamp_write_gap=stamp_write_gap)

        async def open_store(i):
            await asyncio.sleep(open_delay)  # the store is down (or slow) at boot: the consumers and the drain do not wait for it
            store = PgResumeClaimStore(LOG, pg.client(i), 3)
            now = await store.open_check()
            # The product opens the store some time after the process started: its boot is the store's time less the process's age.
            age = (asyncio.get_running_loop().time() - world.pods[i].started_at) if boot_reference else 0.0
            store.boot_ms = rc.boot_reference_ms(now, age_seconds=age)
            rc.set_active_store(store)
            return store

        world.open_store = open_store
        with world.patched():
            world.make_rows()
            now = pg.now_ms()
            for cid, fields in rows_patch.items():
                world.rows[cid].update({k: (v(now) if callable(v) else v) for k, v in fields.items()})
            world.make_rows = lambda: None
            world.leases_unreadable = leases_unreadable
            for cid in alive or ():
                world.running[cid] = asyncio.get_running_loop().time() - 4000
            world.start()
            for cid, at in (users or {}).items():
                asyncio.get_running_loop().call_later(at, lambda c=cid: world.publish(c, "user", None, -1))
            await world.settle(limit)
            for cid in alive or ():
                world.running.pop(cid, None)
            out = {c: list(world.runs[c]) for c in ids}, dict(world.published)
            if seen is not None:
                seen.update(rows={c: dict(r) for c, r in world.rows.items()}, stamps=dict(world.start_stamps))
            await world.close()
        return out

    return run_virtual(go)


# --- QA-G24-64: a row left SYNCING by a killed pod is resumed as soon as no run holds its lease ----------------------------------


@pytest.mark.parametrize("dead_for_s", [60, 600, 1700])
def test_a_run_killed_before_the_replacement_boots_is_resumed_whatever_its_heartbeat_age(dead_for_s) -> None:
    runs, pub = _world_run({"c000": {"status": "SYNCING", "pendingResync": False,
                                     "lastSyncStartedAtTimestamp": lambda now: now - (dead_for_s + 300) * 1000,
                                     "updatedAtTimestamp": lambda now: now - dead_for_s * 1000}})
    assert len(runs["c000"]) == 1, f"killed {dead_for_s} s before the boot: runs={runs['c000']} published={pub}"


@pytest.mark.parametrize(("dead_for_s", "resumed"), [(60, 0), (600, 0), (1700, 0), (2100, 1)])
def test_with_the_leases_unreadable_a_row_is_judged_by_its_heartbeat_and_never_resumed_while_it_may_be_live(dead_for_s, resumed) -> None:
    """The coordinator's store cannot say who holds a lease: fail closed. A SYNCING row whose heartbeat is younger than the stale
    window (30 minutes) may be a live run, so nothing is started (the stale repair frees it later); an older one is dead."""
    runs, pub = _world_run({"c000": {"status": "SYNCING", "pendingResync": False,
                                     "lastSyncStartedAtTimestamp": lambda now: now - (dead_for_s + 300) * 1000,
                                     "updatedAtTimestamp": lambda now: now - dead_for_s * 1000}}, leases_unreadable=True)
    assert len(runs["c000"]) == resumed, f"heartbeat {dead_for_s} s old, leases unreadable: runs={runs['c000']} published={pub}"


def test_a_dead_run_that_started_inside_the_marker_window_is_resumed(monkeypatch) -> None:
    """The window rule (a run that began within the marker window covers a row with nothing owed) is for runs that completed or are
    live: a run that started 10 minutes ago and died 6 minutes ago has served nothing."""
    monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "300")
    runs, pub = _world_run({"c000": {"status": "SYNCING", "pendingResync": False,
                                     "lastSyncStartedAtTimestamp": lambda now: now - 600_000,
                                     "updatedAtTimestamp": lambda now: now - 360_000}})
    assert len(runs["c000"]) == 1, f"dead run not resumed: runs={runs['c000']} published={pub}"


def test_a_run_killed_30_seconds_after_it_started_31_minutes_ago_is_resumed() -> None:
    runs, pub = _world_run({"c000": {"status": "SYNCING", "pendingResync": False,
                                     "lastSyncStartedAtTimestamp": lambda now: now - 1_860_000,
                                     "updatedAtTimestamp": lambda now: now - 1_830_000}})
    assert len(runs["c000"]) == 1, f"dead run not resumed: runs={runs['c000']} published={pub}"


def test_a_dead_full_sync_with_no_flag_and_a_run_since_the_boot_is_still_resumed_not_covered() -> None:
    """An always-owed row (webhook connector) left FULL_SYNCING by a pod that died is resumed too."""
    runs, pub = _world_run({"c000": {"status": "FULL_SYNCING", "pendingResync": False,
                                     "lastSyncStartedAtTimestamp": lambda now: now + 1_000,
                                     "updatedAtTimestamp": lambda now: now - 600_000}}, webhook={"c000"})
    assert len(runs["c000"]) == 1, (runs["c000"], pub)


def test_a_live_run_with_a_stalled_heartbeat_is_not_started_a_second_time() -> None:
    """The lease says the run is alive: its heartbeat (graph writes failing, a stepped clock) does not matter."""
    runs, pub = _world_run({"c000": {"status": "SYNCING", "pendingResync": False,
                                     "lastSyncStartedAtTimestamp": lambda now: now - 4_000_000,
                                     "updatedAtTimestamp": lambda now: now - 1_900_000}}, alive={"c000"}, limit=300.0)
    assert not pub.get("c000"), f"a live run was started again: published={pub}"


def test_a_live_run_with_a_fresh_heartbeat_is_not_started_again() -> None:
    runs, pub = _world_run({"c000": {"status": "SYNCING", "pendingResync": False,
                                     "lastSyncStartedAtTimestamp": lambda now: now - 100_000,
                                     "updatedAtTimestamp": lambda now: now - 10_000}}, alive={"c000"}, limit=300.0)
    assert not pub.get("c000"), f"a live run was started again: published={pub}"


def test_a_flagged_interruption_inside_the_window_is_still_resumed() -> None:
    runs, pub = _world_run({"c000": {"status": "IDLE", "pendingResync": True,
                                     "lastSyncStartedAtTimestamp": lambda now: now - 300_000,
                                     "lastSyncFinishedAtTimestamp": lambda now: now - 120_000}})
    assert len(runs["c000"]) == 1, (runs, pub)


def test_a_connector_that_ran_to_the_end_inside_the_window_is_not_run_again() -> None:
    """The window rule still covers what it is for: an idle row with nothing owed whose run began a few minutes ago."""
    runs, pub = _world_run({"c000": {"status": "IDLE", "pendingResync": False,
                                     "lastSyncStartedAtTimestamp": lambda now: now - 300_000,
                                     "lastSyncFinishedAtTimestamp": lambda now: now - 200_000}})
    assert not runs["c000"], (runs, pub)


# --- QA-G24-65: the covered-row marker --------------------------------------------------------------------------------------------


def test_a_row_served_long_before_the_first_pods_phase_b_reaches_it_is_not_run_again_by_a_pod_booting_after_the_window() -> None:
    """Pod 0's phase B is slow (1 s per reply, 40 flagged rows); a user sync serves c039 at 0.5 s (it runs 5 s); pod 0 reaches c039
    long after and covers it. Pod 1 boots 33 minutes later: past the run's start plus the 32-minute window (the window rule does not
    cover it) but before pod 0's marker expires (written later than the run started). With the marker: nothing; without: a second run."""
    ids = [f"c{i:03d}" for i in range(40)]
    runs, pub = _world_run({}, pods=2, stagger=1980.0, n=40, reply=1.0, flagged=set(ids), users={"c039": 0.5}, limit=6000.0)
    assert len(runs["c039"]) == 1, runs["c039"]


# --- QA-G24-66: rows an earlier run of this very process served -------------------------------------------------------------------


@pytest.mark.parametrize("skew", [0.0, -300.0, 300.0])
@pytest.mark.parametrize("reply", [0.8, 1.2])
def test_always_owed_rows_the_drain_served_before_the_store_opened_are_not_run_again_by_the_same_pod(reply, skew) -> None:
    """QUEUED rows flagged with no finish time (always owed) are run by the startup drain within seconds; the pod's phase B reaches
    them a minute later (a slow store). The pod's boot is the process start on the store's clock, so the drain's run is "since this
    boot": once each."""
    ids = [f"c{i:03d}" for i in range(60)]
    runs, pub = _world_run({}, n=60, reply=reply, flagged=set(ids), queued=set(ids), no_stamp=set(ids), boot_reference=True, limit=6000.0, skew=skew)
    twice = {c: r for c, r in runs.items() if len(r) > 1}
    assert not twice, f"{len(twice)} always-owed rows ran twice in one pod: {list(twice.items())[:3]}"


def test_the_boot_reference_is_the_store_time_less_the_process_age(monkeypatch) -> None:
    monkeypatch.setattr(rc, "_PROCESS_STARTED", rc.time.monotonic() - 90.0)
    ref = rc.boot_reference_ms(1_000_000_000)
    assert 1_000_000_000 - 90_500 <= ref <= 1_000_000_000 - 89_500
    assert rc.boot_reference_ms(1_000_000_000, age_seconds=0.0) == 1_000_000_000


@pytest.mark.parametrize("skew", [-300.0, 300.0])
@pytest.mark.parametrize("open_delay", [0.0, 60.0, 400.0])
def test_a_run_the_drain_started_while_the_store_was_down_is_not_run_again_whatever_the_pod_clock(skew, open_delay) -> None:
    """The drain starts at once, whether the claim store answers or not; its runs stamp their start before the store's clock is known
    (the pod's, 300 s off). The stamp is put on the store's clock before phase B reads it: a pod 300 s behind does not look as if the run
    began before it booted, so a drain-served always-owed row is not published a second time."""
    ids = [f"c{i:03d}" for i in range(20)]
    runs, pub = _world_run({}, n=20, flagged=set(ids), queued=set(ids), no_stamp=set(ids), boot_reference=True, limit=3000.0,
                           skew=skew, open_delay=open_delay)
    twice = {c: r for c, r in runs.items() if len(r) > 1}
    assert not twice, f"{len(twice)} always-owed rows the drain served ran twice (pod clock {skew:+.0f} s, store open after {open_delay:.0f} s): {list(twice.items())[:2]}"


def test_the_stored_start_of_a_run_the_drain_started_is_left_as_the_run_wrote_it() -> None:
    """The run's heartbeat is a compare-and-set keyed on its start time: phase B must not rewrite it (a heartbeat that misses cancels
    the run). The pod clock is 300 s behind; the decision reads the stamp on the store's clock without touching the row."""
    ids = [f"c{i:03d}" for i in range(10)]
    seen: dict = {}
    _world_run({}, n=10, flagged=set(ids), queued=set(ids), no_stamp=set(ids), boot_reference=True, limit=3000.0, skew=-300.0, open_delay=60.0, seen=seen)
    assert seen["stamps"], "the drain ran nothing"
    changed = {c: (seen["stamps"][c], seen["rows"][c]["lastSyncStartedAtTimestamp"]) for c in seen["stamps"]
               if seen["rows"][c]["lastSyncStartedAtTimestamp"] != seen["stamps"][c]}
    assert not changed, f"the stored start differs from the one the run stamped (its heartbeat would miss): {list(changed.items())[:2]}"


@pytest.mark.parametrize("skew", [-300.0, 300.0])
def test_a_run_whose_start_is_not_on_the_row_yet_when_phase_b_reads_it_is_not_started_again(skew) -> None:
    """A user's sync took its start stamp (pod clock, store not open yet) and the write is still in flight when phase B reads the row:
    the row shows the previous start, the always-owed rule would publish the connector again. A stamp this process took is read on
    the store's clock whatever the row shows."""
    runs, pub = _world_run({}, n=3, flagged={"c000"}, no_stamp={"c000"}, boot_reference=True, limit=3000.0, skew=skew, open_delay=4.0,
                           users={"c000": 0.5}, stamp_write_gap=30.0)
    assert len(runs["c000"]) == 1, f"the connector ran {len(runs['c000'])} times: {runs['c000']} published={pub}"
