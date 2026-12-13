"""Worlds the QA generators cannot draw (``committed_rsim``): records that finish, other limits, a light pool with its own landing, two
workers, a permit that never says ``land()``, and the adaptive record tick. Each named world is a regression pin for a finding of the
design review of the committed-memory ledger; the batches state the throughput claim."""
from __future__ import annotations

import dataclasses
import random

import pytest

from tests.unit.services.resource_governor import committed_rsim as rs

W = rs.W


# -- named worlds ---------------------------------------------------------------------------------------------------------
def test_records_that_land_slowly_and_say_land_early_are_sized_by_the_first_cohort_and_only_the_gate_saves_the_world() -> None:
    """1.126 GiB records (7.5x declared) landing over 134 s, ``land()`` at 10 %: the ledger holds the pool at three records. P5 admits a
    fourth and is killed; so is a ledger whose ``admits`` always says yes, which is what makes this the negative control of the gate."""
    world = W(limit=12.0, cpus=4.0, start=0.717, per_h=1.126, landing=134.4, land_frac=0.1, steps=((20.1, -1.65), (161.3, 0.85)))
    ours = rs.simulate(world)
    assert ours["killed_at"] is None and ours["adm_h"] == 3 and ours["peak"] < 0.95
    assert rs.simulate(world, "noledger")["killed_at"] is not None
    assert rs.simulate(world, "admit_all")["killed_at"] is not None


def test_land_at_ten_percent_with_a_relief_the_reservations_do_not_vanish_while_memory_still_rises() -> None:
    world = W(limit=4.0, cpus=4.0, start=0.549, per_h=0.599, landing=69.3, land_frac=0.1, steps=((39.8, -1.52),))
    assert rs.simulate(world)["killed_at"] is None


def test_a_fast_turnover_world_does_not_hold_the_prior_for_good() -> None:
    """0.151 GiB records held 6.8 s, ``land()`` at 20 %, a light pool: the ratio can fall again (turnover fall), so the pool is not held at the prior."""
    world = W(limit=12.0, cpus=16.0, start=0.432, per_h=0.151, landing=9.1, land_frac=0.2, hold=6.8, per_l=0.02, steps=((28.5, -1.95), (44.5, 1.95)), horizon=450.0, hold_jitter=0.3)
    ours, p5 = rs.simulate(world), rs.simulate(world, "noledger")
    assert ours["killed_at"] is None
    assert ours["done_h"] >= 0.7 * p5["done_h"]


@pytest.mark.parametrize(
    "world",
    [
        W(limit=6.5, cpus=4.0, start=0.366, per_h=1.066, landing=32.5, land_frac=None, hold=78.0, free_lag=25.0, steps=((24.0, -1.14), (140.3, 1.14)), horizon=450.0, hold_jitter=0.3),
        W(limit=12.0, cpus=16.0, start=0.895, per_h=0.464, landing=74.7, land_frac=None, hold=141.1, free_lag=25.0, per_l=0.02, steps=((13.6, -4.47),), horizon=450.0, hold_jitter=0.3),
    ],
    ids=["records-held-78s-memory-returned-25s-late", "start-at-90-percent-with-a-light-pool"],
)
def test_worlds_where_records_finish_and_their_memory_returns_late_survive(world: W) -> None:
    assert rs.simulate(world)["killed_at"] is None


def test_the_light_pool_has_its_own_horizon() -> None:
    """Heavy records land over 200 s and light ones over 5 s: the ledger's heavy horizon is long, its light one short."""
    from app.services.resource_governor.models import Pool

    world = W(limit=16.0, cpus=8.0, start=0.30, per_h=0.5, landing=200.0, per_l=0.02, landing_l=5.0, hold=40.0, land_frac=0.5, horizon=200.0)
    result = rs.simulate(world, trace=True)
    assert result["killed_at"] is None
    assert result["adm_l"] > 15 and result["done_l"] > 0
    led = rs.LAST_LEDGER[0]
    assert led._horizon(Pool.INDEX_LIGHT) < 20.0 < led._horizon(Pool.INDEX_HEAVY)


@pytest.mark.parametrize(
    "world",
    [
        W(limit=16.0, cpus=16.0, start=0.876, per_h=0.323, landing=180.0, land_frac=0.1, steps=((4.3, -3.27), (119.6, 1.68)), workers=2),
        W(limit=16.0, cpus=16.0, start=0.538, per_h=0.245, landing=30.6, land_frac=None, hold=97.8, retain=0.5, per_l=0.02,
          steps=((79.9, -3.45), (167.3, 3.45)), horizon=450.0, hold_jitter=0.3, workers=2),
    ],
    ids=["w2B-848481-318-two-workers-landing-180s", "w2C-848481-268-two-workers-retake-after-87s"],
)
def test_worlds_where_the_consumers_land_signal_comes_long_before_the_memory_has_landed_survive(world: W) -> None:
    """QA's named worlds: ``land()`` at 10 % of a landing of 180 s (the consumer says it at its first embedding batch) with two workers, and two
    workers where memory is retaken 87 s after a relief. The reference (P5) survives both at peaks of 0.94 and 0.96; so must the ledger."""
    assert rs.simulate(world)["killed_at"] is None


_LAND10_66S = W(limit=16.0, cpus=8.0, start=0.901, per_h=1.013, landing=66.6, land_frac=0.1, steps=((1.0, -6.39),))


def test_the_world_where_land_comes_at_ten_percent_of_a_66_second_landing_is_one_the_reference_survives() -> None:
    """B/626261 #306: 1.01 GiB records (6.75x declared) landing over 66 s, ``land()`` at 6.7 s. P5 survives at a peak of 0.902."""
    assert rs.simulate(_LAND10_66S, "noledger")["killed_at"] is None


@pytest.mark.xfail(strict=False, reason="known limit: the horizon cannot follow a rise the younger records could explain (B/626261 #306)")
def test_known_limit_early_land_with_a_landing_of_66_seconds_and_records_admitted_every_interval() -> None:
    """The rule that fixes this world (a rise the records inside their horizon cannot explain lengthens the horizon, and nothing else) loses
    B/314159 #133 and B/271828 #143 and kills three more worlds of QA's land()-10 % batch: no rule found moves only this one."""
    assert rs.simulate(_LAND10_66S)["killed_at"] is None


# -- known limits (stated, pinned) ---------------------------------------------------------------------------------------
def test_records_that_never_say_land_and_land_over_more_than_the_first_horizon_are_reserved_while_memory_still_rises() -> None:
    """B/314159 #133: 0.759 GiB records landing over 177 s, ``land()`` never said, adaptive tick, a 16 GiB cgroup that frees 6 GiB at 12 s. The
    horizon (90 s until five records have landed) is lengthened while the memory of records admitted together keeps rising with no admission
    in the interval (the landing horizon is read from the memory, not only from the lead time). P5 survives at a peak of 0.894."""
    world = W(limit=16.0, cpus=16.0, start=0.571, per_h=0.759, landing=177.3, land_frac=None, steps=((12.0, -6.21),), adaptive=True)
    assert rs.simulate(world)["killed_at"] is None


def test_two_workers_where_p5_dies_too_the_ledger_survives_and_does_not_make_it_worse() -> None:
    """A/20265 #153: two workers, 0.57 GiB records on a 4 GiB cgroup; today survives at a peak of 0.937 and P5 does not. Two workers read each
    other's releases as relief (known limit); in this world the ledger gets through (a regression pin of what the ledger does here)."""
    world = W(limit=4.0, cpus=4.0, start=0.703, per_h=0.57, landing=74.4, steps=((30.8, -1.96),), workers=2)
    assert rs.simulate(world, "noledger")["killed_at"] is not None
    assert rs.simulate(world)["killed_at"] is None


_RETAKE = W(limit=8.0, cpus=4.0, start=0.482, per_h=0.963, landing=34.6, land_frac=0.1, steps=((31.4, -2.25), (177.1, 1.31)))


def test_the_reference_survives_the_retake_world() -> None:
    """B/424243 #272: another process frees 2.25 GiB at 31 s and takes 1.31 GiB back at 177 s; the relief is held for 60 s, so three more 0.96 GiB
    records are admitted into it at about 105 s. The reference (P5) survives at a peak of 0.966."""
    assert rs.simulate(_RETAKE, "noledger")["killed_at"] is None


def test_memory_that_comes_back_after_longer_than_the_relief_hold_does_not_kill_this_world() -> None:
    """B/424243 #272 (killed by the earlier ledger, whose horizon ignored the rise): the retake after the 60 s hold is survived now. A regression
    pin of what the ledger does here, not a promise about retakes in general: the hold is as long as the longest retake QA's generators draw."""
    assert rs.simulate(_RETAKE)["killed_at"] is None


def test_a_landing_ten_times_the_time_to_the_first_batch_is_reserved_for_its_whole_length() -> None:
    """B/271828 #143, adaptive tick: 0.34 GiB records landing over 228 s with ``land()`` at 10 % (lead 23 s, base horizon 46 s): while the memory
    keeps rising with no admission the horizon follows it, and the pool stops at seven records instead of nine."""
    world = W(limit=6.5, cpus=8.0, start=0.573, per_h=0.34, landing=228.3, land_frac=0.1, steps=((6.6, -0.43), (46.0, 0.42)), adaptive=True)
    assert rs.simulate(world)["killed_at"] is None
    assert rs.simulate(world)["adm_h"] <= 7


# -- batches --------------------------------------------------------------------------------------------------------------
def _batch(kind: str, seed: int, n: int, *, adaptive: bool = False) -> tuple[list[dict], list[dict]]:
    rng = random.Random(seed)
    worlds = [rs.gen(kind, rng) for _ in range(n)]
    worlds = [dataclasses.replace(w, adaptive=adaptive) for w in worlds]
    return [rs.simulate(w) for w in worlds], [rs.simulate(w, "noledger") for w in worlds]


@pytest.mark.timeout(120)
@pytest.mark.parametrize("seed", [770031, 880099], ids=["fitted-on", "never-used"])
@pytest.mark.parametrize("kind", ["A", "B", "C"])
def test_a_batch_kills_fewer_and_keeps_the_work(kind: str, seed: int) -> None:
    ours, p5 = _batch(kind, seed, 60)
    assert sum(r["killed_at"] is not None for r in ours) < sum(r["killed_at"] is not None for r in p5)
    both = [(a, b) for a, b in zip(ours, p5, strict=True) if a["killed_at"] is None and b["killed_at"] is None]
    assert both
    if kind == "C":  # the primary throughput claim: completed work, in the worlds both survive
        assert sum(a["done150"] for a, _ in both) >= 0.9 * sum(b["done150"] for _, b in both)
    assert sum(a["by150"] for a, _ in both) >= 0.85 * sum(b["by150"] for _, b in both)


@pytest.mark.timeout(120)
@pytest.mark.parametrize("kind", ["A", "C"])
def test_the_adaptive_tick_reads_the_ledger_and_kills_fewer(kind: str) -> None:
    """With the record tick wired (the service's default mode) the tick's memory step and the reader take the ledger's figure; the pools are
    killed less often than with a ledger that reserves nothing. (P5's own tick estimate no longer exists in this tree; the probes compare with
    the P5 tree.)"""
    ours, p5 = _batch(kind, 314159, 40, adaptive=True)
    assert sum(r["killed_at"] is not None for r in ours) < sum(r["killed_at"] is not None for r in p5)


def test_a_clock_that_does_not_start_at_zero_changes_nothing_for_the_worlds_the_ledger_is_judged_on() -> None:
    world = W(limit=12.0, cpus=4.0, start=0.717, per_h=1.126, landing=134.4, land_frac=0.1, steps=((20.1, -1.65), (161.3, 0.85)))
    shifted = dataclasses.replace(world, clock_offset=50_000.0)
    assert rs.simulate(shifted)["killed_at"] is None
    assert rs.simulate(shifted)["adm_h"] == rs.simulate(world)["adm_h"] == 3


def test_the_tick_is_given_the_ledgers_figure_for_its_step(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.resource_governor import record_concurrency as rc

    seen: list[float] = []
    original = rc.PoolController.step

    def spy(self: object, signals: object) -> object:
        seen.append(signals.outstanding_gb)  # type: ignore[attr-defined]
        return original(self, signals)  # type: ignore[arg-type]

    monkeypatch.setattr(rc.PoolController, "step", spy)
    rng = random.Random(314159)
    for _ in range(12):
        rs.simulate(dataclasses.replace(rs.gen("A", rng), adaptive=True))
    assert seen and max(seen) > 0.0
