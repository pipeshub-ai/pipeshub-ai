"""A short, scripted chaos run of the code sandbox capacity system.

Five query worker processes and one indexing process share a private state
directory (``sandbox_chaos.py`` has the details and the long-run driver).
The phases and faults follow a fixed script, so each run meets the same
kinds of trouble in the same order: a worker killed while it holds slots, a
stopped worker, a damaged live record and yield signal, a wall-clock jump,
readings that disappear, the alert leader killed, a flaky store and a
damaged load file. Chat timing stays random, so the checks are invariants,
not exact counts.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from tests.integration.chaos.sandbox_chaos import (
    AlertCfg,
    ChaosConfig,
    Controller,
    alert_settings,
    run_chaos,
)

if TYPE_CHECKING:
    from pathlib import Path

pytest.importorskip("fcntl")
pytestmark = [pytest.mark.chaos, pytest.mark.slow, pytest.mark.timeout(150)]


def _ci_config() -> ChaosConfig:
    # Many orgs, so most storm waits find every slot taken by other orgs: a wait at an org's own
    # cap counts as its share, not as host load, and would not raise the alert checked below.
    return ChaosConfig(
        name="ci", seed=11, duration_s=42.0, workers=5, indexers=1,
        machine_gib=16.0, cpus=1.4, min_total=1, org_cap=1, orgs=8, expected_ceiling=2,
        alert=AlertCfg(window_s=10, eval_s=1.0, warn_busy_pct=40, warn_min_waited=3,
                       crit_min_refused=3, crit_refused_pct=5, cooldown_s=30),
        fault_every_s=0.0,
        phase_script=[(0, "normal"), (3, "storm"), (10, "memory"), (15, "calm")],
        # The clock jump comes after the storm and the memory phase: a jump forward empties the alert
        # window at once, so one inside the storm can leave neither side of it with an alert's worth
        # of refusals (test_the_slow_storm_keeps_its_alert_across_the_clock_jump).
        fault_script=[
            (2, "kill"), (5, "stop_cont"), (7, "corrupt_live"),
            (9, "kill_leader"), (11, "corrupt_yield"), (12, "reading_gone"), (13, "kv_flaky"),
            (14.5, "clock_fwd"), (16, "corrupt_load"), (18, "kill"),
        ],
        drain_s=20.0,
        # The alert checked below needs three refusals in the load files before the clock jump. The storm's chats
        # arrive at random and the faults inside it stop or kill some of the workers sending them, and a refusal the
        # leader made in the 2 s before it is killed never reaches its file. Loaded runners ended storms with three
        # refusals, one lost that way, and no alert. The script waits at the end of the storm until the alert runner
        # has published a critical alert (test_a_storm_too_short_to_raise_an_alert_is_held_until_its_load_can).
        storm_alert_hold_s=20.0,
    )


def test_the_slow_storm_keeps_its_alert_across_the_clock_jump(tmp_path: Path) -> None:
    """The storm a slow runner produced (its slot refusals came late, at 6.6, 7.5, 8.5 and 9.2 s), replayed on the real load
    ledger, alert window and evaluator with the script's clock jump: an alert must still fire. With the jump at 8 s, inside
    the storm, the refusals were split 2 and 2 by the jump and by a minute boundary between them, and none fired."""
    from app.agent_loop_lib.sandbox.capacity import HoldReason
    from app.agent_loop_lib.sandbox.load_ledger import MINUTE_S, LoadLedger
    from app.services.sandbox_alerts.evaluator import evaluate
    from app.services.sandbox_alerts.window import read_window

    cfg = _ci_config()
    settings = alert_settings(cfg)
    jump_at = next(at for at, fault in cfg.fault_script if fault == "clock_fwd")
    jump = 30.0  # within the harness's 10 to 90 s
    start = 1_800_000_000 - 8.0  # a minute boundary between the second and the third refusal, as on the slow run
    assert start % MINUTE_S == MINUTE_S - 8.0
    now = [start]
    ledger = LoadLedger(tmp_path / "state", mode="compose", clock=lambda: now[0], backed_off=lambda: False)
    refusals = [6.6, 7.5, 8.5, 9.2]
    levels = []
    for step in range(1, 160):
        t = step / 10
        now[0] = start + t + (jump if t >= jump_at else 0.0)
        if refusals and t >= refusals[0]:
            refusals.pop(0)
            ledger.outcome("refused", 0.5, HoldReason.SLOTS_FULL)
            assert ledger.flush()
        if step % 10 == 0:  # one evaluation a second, as the runner's eval_s
            levels.append(evaluate(read_window(tmp_path / "state" / "load", now[0], settings.window_s), settings).level)
    assert "critical" in levels, levels


def test_a_storm_too_short_to_raise_an_alert_is_held_until_its_load_can(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A storm of fixed length can end before its load raises an alert: its chats arrive at random, and the scripted
    faults stop or kill some of the workers sending them. This storm ends by its script before the workers are up,
    so only a run that holds the script until the alert runner publishes a critical alert sees one. The first check
    is forced to say no, so the hold runs even if an alert were somehow out by then."""
    real_alerted = Controller.alerted
    checks: list[bool] = []

    def not_alerted_at_first_check(self: Controller) -> bool:
        checks.append(True)
        return len(checks) > 1 and real_alerted(self)

    monkeypatch.setattr(Controller, "alerted", not_alerted_at_first_check)
    result = run_chaos(_hold_config(), tmp_path / "run")
    assert not result["problems"], result["problems"]
    held = _storm_held(tmp_path / "run")
    assert len(held) == 1 and held[0]["alerted"] and held[0]["seconds"] > 0, held
    assert result["alerts"]["alerts"].get("critical", 0) >= 1, result["alerts"]


def test_a_storm_whose_alert_is_already_out_ends_unheld_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the alert runner has already published a critical alert at the storm's end, the script is not held,
    and the end is still logged (0 s, alerted)."""
    monkeypatch.setattr(Controller, "alerted", lambda self: True)
    run_chaos(_hold_config(duration_s=2.0, drain_s=2.0), tmp_path / "run")
    held = _storm_held(tmp_path / "run")
    assert [(f["seconds"], f["alerted"]) for f in held] == [(0.0, True)], held


def test_each_storm_gets_its_own_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The hold budget is per storm: a first storm that uses all of it does not cut the second one short."""
    monkeypatch.setattr(Controller, "alerted", lambda self: False)
    cfg = _hold_config(
        duration_s=3.0, drain_s=2.0, storm_alert_hold_s=1.0,
        phase_script=[(0, "storm"), (0.2, "calm"), (0.4, "storm"), (0.6, "calm")],
    )
    run_chaos(cfg, tmp_path / "run")
    faults = _faults(tmp_path / "run")
    held = [f for f in faults if f["e"] == "storm_held"]
    assert [(f["seconds"] >= 1.0, f["alerted"]) for f in held] == [(True, False), (True, False)], held
    phases = [f for f in faults if f["e"] == "phase"]
    storm_lengths = [end["t"] - begin["t"] for begin, end in zip(phases, phases[1:]) if begin["phase"] == "storm"]
    assert len(storm_lengths) == 2 and min(storm_lengths) >= 1.0, phases


@pytest.mark.parametrize("phase_script", [
    pytest.param([(0, "storm")], id="last-phase-ends-with-the-run"),
    pytest.param([(0, "storm"), (0, "calm")], id="ends-in-the-pass-it-begins"),
    pytest.param([(0, "storm"), (5, "calm")], id="run-ends-before-the-next-phase"),
])
def test_every_scripted_storm_end_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase_script: list[tuple[float, str]],
) -> None:
    """A storm that runs to the end of the run, and one whose end is due in the same pass as its start, are held
    like any other."""
    monkeypatch.setattr(Controller, "alerted", lambda self: False)
    run_chaos(_hold_config(duration_s=1.0, drain_s=2.0, storm_alert_hold_s=1.0, phase_script=phase_script),
              tmp_path / "run")
    held = _storm_held(tmp_path / "run")
    assert [(f["seconds"] >= 1.0, f["alerted"]) for f in held] == [(True, False)], held


def test_an_alert_on_the_last_check_of_a_hold_is_logged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An alert published by the check that finds the budget spent is still logged as alerted."""
    checks: list[bool] = []

    def alerted_from_the_second_check(self: Controller) -> bool:
        checks.append(True)
        return len(checks) > 1

    monkeypatch.setattr(Controller, "alerted", alerted_from_the_second_check)
    # A budget shorter than one pass: the second check is the one that finds it spent.
    run_chaos(_hold_config(duration_s=1.0, drain_s=2.0, storm_alert_hold_s=0.001), tmp_path / "run")
    held = _storm_held(tmp_path / "run")
    assert [(f["seconds"] > 0, f["alerted"]) for f in held] == [(True, True)], held


def test_no_scripted_fault_after_a_storm_end_runs_before_its_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fault due at the storm's end waits for the hold even when the storm and its end are due in one pass."""
    monkeypatch.setattr(Controller, "alerted", lambda self: False)
    cfg = _hold_config(duration_s=1.0, drain_s=2.0, storm_alert_hold_s=1.0,
                       phase_script=[(0, "storm"), (0, "calm")], fault_script=[(0, "clock_fwd")])
    run_chaos(cfg, tmp_path / "run")
    faults = _faults(tmp_path / "run")
    held = next(f for f in faults if f["e"] == "storm_held")
    clock = next(f for f in faults if f["e"] == "clock")
    assert clock["t"] >= held["t"], (held, clock)


def _hold_config(**overrides: object) -> ChaosConfig:
    return ChaosConfig(**{
        "name": "ci-hold", "seed": 12, "duration_s": 8.0, "workers": 3, "indexers": 1,
        "machine_gib": 16.0, "cpus": 1.4, "min_total": 1, "org_cap": 1, "orgs": 8, "expected_ceiling": 2,
        "alert": AlertCfg(window_s=10, eval_s=1.0, warn_busy_pct=40, warn_min_waited=3,
                          crit_min_refused=3, crit_refused_pct=5, cooldown_s=30),
        "fault_every_s": 0.0, "phase_script": [(0, "storm"), (0.2, "calm")], "fault_script": [],
        "drain_s": 10.0, "storm_alert_hold_s": 30.0, **overrides,
    })


def _faults(run_dir: Path) -> list[dict]:
    return [json.loads(line) for line in (run_dir / "faults.jsonl").read_text().splitlines()]


def _storm_held(run_dir: Path) -> list[dict]:
    return [f for f in _faults(run_dir) if f["e"] == "storm_held"]


def test_capacity_invariants_hold_under_chaos(tmp_path: Path) -> None:
    cfg = _ci_config()
    result = run_chaos(cfg, tmp_path / "run")
    assert not result["problems"], result["problems"]
    # The run met what it was meant to meet.
    assert result["outcomes"].get("granted", 0) > 20, result["outcomes"]
    assert result["outcomes"].get("refused", 0) > 0, result["outcomes"]
    assert result["alerts"]["evaluations"] > 10, result["alerts"]
    assert sum(result["alerts"]["alerts"].values()) >= 1, result["alerts"]
    assert result["drain"]["yield_released_after_s"] is not None
    assert result["concurrency"]["peak"] <= cfg.expected_ceiling
