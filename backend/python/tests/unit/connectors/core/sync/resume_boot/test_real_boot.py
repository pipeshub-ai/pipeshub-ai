"""The boot resume through the product's own boot functions, not the model's stand-ins.

``World(real_open=True)`` runs, per simulated pod, the real ``_sweep_stale_state`` (which starts the claim store's open and defers the
sweep behind it), the real ``_open_claim_store`` and ``ResumeClaimStore.open`` (boot reference, active store), the real
``_start_services_after_resume`` (phase A, the consumers, the drain, phase B) and the real stamping of a run's start
(``run_start_stamp``), with a fake store whose open can be delayed and a clock of its own for each pod. Each pod has its own
process state in ``resume_claim``, so a peer cannot read another pod's memory."""
# ruff: noqa: ANN202
from __future__ import annotations

import asyncio
import logging

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync.resume_claim import PgResumeClaimStore
from tests.support.resume_fake_pg import FakePg
from tests.support.resume_world import World, run_virtual

LOG = logging.getLogger("real_boot")


def _boot(*, n: int = 30, pods: int = 1, skews: list[float] | None = None, open_after: list[float] | None = None, reply: float = 0.3,
          stagger: float = 0.0, always_owed: bool = True, limit: float = 6000.0, local_coordinator: bool = False, slow_sweep: float = 0.0,
          users: dict | None = None, webhook: bool = False, sweep_flags: str | None = None):
    ids = [f"c{i:03d}" for i in range(n)]

    async def go():
        pg = FakePg(reply)
        world = World(ids, pods=pods, stagger=stagger, flagged=set(ids) if always_owed else set(), queued=set(ids) if always_owed else set(),
                      no_stamp=set(ids) if always_owed else set(), webhook=set(ids) if webhook else set(), store_now_ms=lambda: pg.now_ms(), run_seconds=5.0, skews=skews,
                      stamp_pod=0, real_open=True, local_coordinator=local_coordinator)

        async def open_store(i):
            await asyncio.sleep((open_after or [0.0] * pods)[i])
            return PgResumeClaimStore(LOG, pg.client(i), 3)

        world.open_store = open_store
        with world.patched():
            if slow_sweep:
                from unittest.mock import patch

                async def slow(graph_provider, logger):
                    await asyncio.sleep(slow_sweep)
                    if sweep_flags:  # what the real sweep does to a row a crash left behind: idle, interrupted, owed a resume
                        row = world.rows[sweep_flags]
                        row.update(status="IDLE", pendingResync=True, lastSyncFinishedAtTimestamp=pg.now_ms())
                    world.sweeps.append((-2, rc.coordination_now_ms() - world.store_now_ms()))

                sweep_patch = patch("app.connectors_main.reset_stale_sync_state", slow)
                sweep_patch.start()
            if sweep_flags:
                world.make_rows()
                world.rows[sweep_flags].update(status="SYNCING", pendingResync=False, lastSyncStartedAtTimestamp=pg.now_ms() - 60_000,
                                               updatedAtTimestamp=pg.now_ms() - 120_000)
                world.make_rows = lambda: None
            world.start()
            for cid, at in (users or {}).items():
                asyncio.get_running_loop().call_later(at, lambda c=cid: world.publish(c, "user", None, -1))
            await world.settle(limit)
            out = {c: list(world.runs[c]) for c in ids}, list(world.sweeps), dict(world.published)
            await world.close()
            if slow_sweep:
                sweep_patch.stop()
        return out

    return run_virtual(go)


def _twice(runs: dict) -> dict:
    return {c: r for c, r in runs.items() if len(r) > 1}


@pytest.mark.parametrize("skew", [-300.0, 0.0, 300.0])
@pytest.mark.parametrize("open_after", [0.0, 60.0])
def test_a_single_pod_whose_store_opens_late_runs_each_always_owed_row_once(skew, open_after) -> None:
    runs, _, _ = _boot(skews=[skew], open_after=[open_after])
    assert not _twice(runs), f"{len(_twice(runs))} rows ran twice (pod {skew:+.0f} s, store open after {open_after:.0f} s)"
    assert all(runs[c] for c in runs), "a row was left unstarted"


@pytest.mark.parametrize("skew", [-300.0, 300.0])
def test_a_peer_does_not_run_again_what_another_pods_drain_started_on_that_pods_clock(skew) -> None:
    """Pod 0's clock is off; its drain starts the always-owed rows before its store is open, and its store opens last. Pod 1 (clock
    right) decides while pod 0's start still has no store-clock time: it is the row, not pod 0's memory, that tells pod 1 the
    connector was started. (Webhook connectors: always owed, so a later pod's phase A sees them owed whatever the drain has done.)"""
    runs, _, _ = _boot(pods=2, skews=[skew, 0.0], open_after=[60.0, 20.0], stagger=1.0, webhook=True)
    assert not _twice(runs), f"{len(_twice(runs))} of 30 rows ran twice (pod 0 {skew:+.0f} s): {list(_twice(runs).items())[:2]}"


def test_the_start_up_sweep_runs_on_the_store_clock_even_when_the_store_opens_late() -> None:
    _, sweeps, _ = _boot(pods=1, skews=[-300.0], open_after=[40.0], always_owed=False, n=3)
    assert sweeps, "the sweep never ran"
    assert all(abs(delta) < 5_000 for _, delta in sweeps), f"the sweep stamped from the pod's clock: {sweeps}"


def test_phase_b_decides_nothing_until_the_deferred_sweep_has_finished() -> None:
    """The sweep (deferred behind a store that opens after 20 s) takes 100 s; a flagged connector is not published before it ends."""
    runs, sweeps, _ = _boot(pods=1, always_owed=False, n=3, open_after=[20.0], slow_sweep=100.0, limit=3000.0)
    assert sweeps
    # every run of a resumed connector begins after the sweep (open at ~20 s + 100 s)
    # (the rows here carry nothing owed: phase B publishes them all once it decides)
    starts = [t for r in runs.values() for t, _ in r]
    assert starts and min(starts) >= 119.0, f"a connector was resumed while the sweep was still running: {sorted(starts)[:3]}"


def test_phase_b_reads_the_rows_the_deferred_sweep_left_behind() -> None:
    """A crashed run (started a minute ago, no lease) is found by the sweep, which a slow store defers: it marks the row interrupted. Phase B
    must decide on that row, not on the one phase A read before the sweep: a connector with nothing owed that ran a minute ago is
    covered by the window rule, one interrupted a minute ago is owed a resume."""
    runs, sweeps, _ = _boot(pods=1, always_owed=False, n=2, open_after=[20.0], slow_sweep=10.0, sweep_flags="c000", limit=3000.0)
    assert sweeps
    assert len(runs["c000"]) == 1, f"the interrupted connector was not resumed: {runs['c000']}"
