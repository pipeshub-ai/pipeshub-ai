"""Runs that are alive in one process while another boots, through the real boot tier with heartbeating runs, one OSS coordinator per
process, and the product's stale repair every few minutes.

The rule these cells hold: a licence is never begun on a connector whose run is alive (a concurrent start), at any clock skew; a live run is
never repaired or superseded; a dead row is resumed once, within the stated bound (the first boot at least 30 minutes after a peer first read
a pod-clock heartbeat on it)."""
from __future__ import annotations

import pytest

from tests.support.resume_cells import NEVER, cell, summary

SKEWS = [0.0, -299.0, 299.0, -301.0, -3600.0, -86400.0, 86400.0]
LIVENESS = ["oss_local", "leases_unreadable"]


# --- a live run of an always-owed connector, started on the store's clock before a later boot: the catch-up is owed to the row ----------
@pytest.mark.parametrize("kind", ["webhook", "queued"])
@pytest.mark.parametrize("liveness", ["oss_local", "leases", "leases_unreadable"])
def test_a_store_clock_live_run_of_an_always_owed_row_is_not_licensed_again_by_a_later_boot(liveness, kind) -> None:
    """Skew 0, stores open at once. The drain's runs start on the store's clock at ~2 s and live 1 h, beating. Pod 1 boots at 20 s, pod 2 at
    600 s, and whichever process consumes their events (always another pod's: this process cannot see the run) admits them. No licence is
    ever begun on a live run; the catch-up is owed to the run's row and runs once, after it."""
    o = cell(skews=[0.0, 0.0, 0.0], boots=[0.0, 20.0, 600.0], open_after=[0.0, 0.0, 0.0], stamp_pod=-1, run_seconds=3600.0, kind=kind,
             liveness=liveness, limit=12000.0, consumer_pod=lambda cid, publisher: (publisher + 1) % 3)
    print(summary(f"STORELIVE liveness={liveness} kind={kind}", o))
    assert not o["live_licences"], f"{len(o['live_licences'])} licences begun on live rows: {o['live_licences'][:3]}"
    assert not o["superseded"], f"live runs superseded: {o['superseded'][:3]}"
    assert o["rep"]["unstarted"] == 0
    if kind == "webhook":
        assert o["rep"]["webhook_missed"] == 0, "the catch-up each boot owed a webhook connector was run (once, after the live run)"


# --- a live run longer than several stale windows, heartbeating on its writer's pod clock, read by many pods and repair passes ---------
@pytest.mark.parametrize("liveness", LIVENESS)
@pytest.mark.parametrize("w", SKEWS)
def test_a_long_live_run_with_a_pod_clock_heartbeat_is_never_licensed_nor_repaired(w, liveness) -> None:
    """The writer (pod 0, clock ``w`` off, its store never opens) runs the drain's runs for 2 h, beating every 60 s on its pod clock. Pods boot
    at 20 s, 1000 s, 2500 s, 4000 s and 6000 s (each notes), and every pod runs the stale repair every 300 s."""
    o = cell(skews=[w, 0.0, 0.0, 0.0, 0.0, 0.0], boots=[0.0, 20.0, 1000.0, 2500.0, 4000.0, 6000.0], open_after=[NEVER, 5.0, 5.0, 5.0, 5.0, 5.0],
             run_seconds=7200.0, liveness=liveness, repair_every=300.0, limit=12000.0)
    print(summary(f"LONGLIVE w={w} liveness={liveness}", o))
    assert not o["live_licences"], f"licences begun on live rows: {o['live_licences'][:3]}"
    assert not o["live_repairs"], f"live runs repaired: {o['live_repairs'][:3]}"
    assert not o["superseded"], f"live runs superseded: {o['superseded'][:3]}"


@pytest.mark.parametrize("w", [-3600.0, 0.0])
def test_a_run_that_never_beats_reads_dead_after_a_stale_window(w) -> None:
    """The control of the cells above: with runs that never beat, a run alive past a stale window is indistinguishable from a dead one, which
    is why the World's runs beat."""
    o = cell(skews=[w, 0.0, 0.0, 0.0], boots=[0.0, 20.0, 2500.0, 4000.0], open_after=[NEVER, 5.0, 5.0, 5.0], run_seconds=7200.0,
             liveness="oss_local", repair_every=300.0, limit=12000.0, heartbeat=False)
    assert o["live_licences"] or o["live_repairs"], "expected: a non-beating run is taken for dead"


@pytest.mark.parametrize("w", [-3600.0, 86400.0])
def test_the_minimum_stale_window_never_declares_a_beating_run_dead(w, monkeypatch) -> None:
    monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "1")  # clamped to 5 heartbeats (300 s)
    o = cell(skews=[w, 0.0, 0.0, 0.0], boots=[0.0, 20.0, 400.0, 800.0], open_after=[NEVER, 5.0, 5.0, 5.0], run_seconds=3600.0,
             liveness="oss_local", repair_every=60.0, limit=6000.0)
    assert not o["live_licences"] and not o["live_repairs"] and not o["superseded"]


@pytest.mark.parametrize("readers", [(-3600.0, 3600.0, -299.0, 299.0, 0.0), (-86400.0, -86400.0, -86400.0, -86400.0, -86400.0)])
@pytest.mark.parametrize("w", [-3600.0, 0.0, 86400.0])
def test_skewed_readers_never_license_or_repair_a_long_live_run(w, readers) -> None:
    """A note is on the store's clock whatever the noter's own clock (a pod-clock note would declare a beating run dead)."""
    o = cell(skews=[w, *readers], boots=[0.0, 20.0, 1000.0, 2500.0, 4000.0, 6000.0], open_after=[NEVER, 5.0, 5.0, 5.0, 5.0, 5.0],
             run_seconds=7200.0, liveness="oss_local", repair_every=300.0, limit=12000.0)
    assert not o["live_licences"] and not o["live_repairs"] and not o["superseded"]


@pytest.mark.parametrize("w", [-3600.0, -299.0])
def test_a_live_run_of_a_pod_on_the_override_is_never_licensed_by_a_claiming_peer(w) -> None:
    """Pod 0 runs with CONNECTOR_RESUME_WITHOUT_CLAIM (its clock ``w`` off): its runs beat on its clock marked ``store``. Pod 1 (store open)
    boots at 20 s and 2500 s with OSS's coordinator."""
    from unittest.mock import patch

    from tests.support.resume_world import _POD

    with patch("app.connectors_main.resume_without_claim", lambda: _POD.get() == 0):
        o = cell(skews=[w, 0.0, 0.0], boots=[0.0, 20.0, 2500.0], open_after=[NEVER, 5.0, 5.0], run_seconds=7200.0, liveness="oss_local",
                 repair_every=300.0, limit=12000.0)
    assert not o["live_licences"] and not o["live_repairs"], (o["live_licences"][:3], o["live_repairs"][:3])


# --- the stated bound for a dead row with a pod-clock heartbeat ---------------------------------------------------------------------
@pytest.mark.parametrize("liveness", LIVENESS)
@pytest.mark.parametrize("gap", [1500.0, 1790.0, 1800.0, 1805.0, 1810.0, 1830.0, 1900.0])
def test_bound_for_a_dead_pod_clock_row(gap, liveness) -> None:
    """Dead rows (pod-clock start and heartbeat, writer skew -300 s, killed at 0). Pod 1 boots at 1900 s and notes; pod 2 boots ``gap`` s
    later. Resumed by the first boot at least 30 minutes after the first read, never twice."""
    o = cell(skews=[-300.0, 0.0, 0.0], boots=[0.0, 1900.0, 1900.0 + gap], open_after=[NEVER, 0.0, 0.0], dead=-300.0, crash={0: 0.0},
             liveness=liveness, limit=9000.0)
    first = [r[0][0] for r in o["runs"].values() if r]
    assert not o["live_licences"]
    assert all(len(r) <= 1 for r in o["runs"].values()), "a dead row resumed twice"
    if gap > 1800.0 + 5.0:
        assert len(first) == len(o["runs"]), f"gap {gap}: {len(o['runs']) - len(first)} dead rows not resumed by the first boot 30 min after the note"


@pytest.mark.parametrize("w", [-300.0, -86400.0])
def test_bound_with_repair_passes_and_no_later_boot(w) -> None:
    """No pod boots after the first reader; every pod runs the stale repair every 300 s. The dead rows are marked failed and owed within
    note + 30 min + one pass (resumed only by a later boot, schedule or user)."""
    o = cell(skews=[w, 0.0, 0.0], boots=[0.0, 1900.0, 1910.0], open_after=[NEVER, 0.0, 0.0], dead=w, crash={0: 0.0}, liveness="oss_local",
             repair_every=300.0, limit=9000.0, hold_until=6000.0)
    assert not o["live_licences"]
    assert len(o["dead_repairs"]) == len(o["runs"]), f"dead rows not repaired: {len(o['runs']) - len(o['dead_repairs'])}"
    assert all(t <= 1900.0 + 1800.0 + 300.0 + 300.0 + 60.0 for _, t, _ in o["dead_repairs"]), o["dead_repairs"][:3]


@pytest.mark.parametrize("reader", [-3600.0, 3600.0, -299.0, 299.0])
def test_bound_with_a_skewed_first_reader(reader) -> None:
    """The first reader's clock is off; its note is on the store's clock (its measured offset), so the bound is unchanged."""
    o = cell(skews=[-300.0, reader, 0.0], boots=[0.0, 1900.0, 1900.0 + 1830.0], open_after=[NEVER, 0.0, 0.0], dead=-300.0, crash={0: 0.0},
             liveness="leases_unreadable", limit=9000.0)
    first = [r[0][0] for r in o["runs"].values() if r]
    assert not o["live_licences"]
    assert len(first) == len(o["runs"]) and min(first) >= 1900.0 + 1800.0, (len(first), min(first) if first else None)


@pytest.mark.parametrize("w", [-299.0, -3600.0, 86400.0])
def test_a_run_that_dies_after_every_boot_is_repaired_by_the_repair_passes_alone(w) -> None:
    """Writer pod 0 (its store never opens, clock ``w`` off) runs the drain's runs, beating on its pod clock; pods 1 and 2 boot at 20 s and 30 s
    (they note the live heartbeat) and run the stale repair every 300 s. Pod 0 is killed at 900 s: its runs stop beating, rows stay SYNCING. No pod
    boots after that: each dead row is repaired (marked failed and owed) by about 900 + 1800 + 2 passes, never stuck."""
    o = cell(skews=[w, 0.0, 0.0], boots=[0.0, 20.0, 30.0], open_after=[NEVER, 5.0, 5.0], run_seconds=7200.0, liveness="oss_local",
             repair_every=300.0, crash={0: 900.0}, runs_die=True, limit=9000.0, hold_until=6000.0)
    assert not o["live_licences"] and not o["live_repairs"]
    assert len(o["killed"]) == len(o["runs"])
    assert len(o["dead_repairs"]) == len(o["runs"]), f"{len(o['runs']) - len(o['dead_repairs'])} dead rows never repaired"
    assert all(t <= 900.0 + 1800.0 + 600.0 + 60.0 for _, t, _ in o["dead_repairs"]), o["dead_repairs"][:3]


# --- a live always-owed run on a pod-clock start still owes its catch-up, whatever its age (inside the envelope) ---------------------------
@pytest.mark.parametrize("liveness", ["oss_local", "leases", "leases_unreadable"])
@pytest.mark.parametrize("w", [0.0, 299.0, -299.0])
@pytest.mark.parametrize("boot", [20.0, 300.0, 590.0, 620.0, 1500.0])
def test_a_live_webhook_run_started_on_a_pod_clock_is_caught_up_once_after_it(boot, w, liveness) -> None:
    """The writer's store never opens, so its drain's runs start and beat on its pod clock (40 minute runs). One peer boots ``boot`` seconds
    after: a pod-clock start says nothing of when, so the live run is never taken for the peer's start; the catch-up is recorded on the
    run's row and runs once, after it, never beside it."""
    o = cell(n=8, skews=[w, 0.0], boots=[0.0, boot], open_after=[NEVER, 3.0], stamp_pod=0, run_seconds=2400.0, kind="webhook", liveness=liveness,
             repair_every=300.0, limit=9000.0, consumer_pod=lambda cid, publisher: 1 if publisher != 1 else 0)
    assert not o["live_licences"] and not o["superseded"] and not o["live_repairs"]
    overlapping = {c: r for c, r in o["runs"].items() if len(r) > 1 and r[1][0] < r[0][0] + 2400.0 - 1.0}
    assert not overlapping, f"a second run started before the first ended: {list(overlapping.items())[:2]}"
    assert o["rep"]["webhook_missed"] == 0, f"{o['rep']['webhook_missed']} catch-ups lost"
