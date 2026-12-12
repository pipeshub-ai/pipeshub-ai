"""series.py on generated worlds with known truth (see worlds.py)."""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import worlds  # noqa: E402

from lt import series  # noqa: E402

SEEDS = (86028157, 16180339, 577215)  # fresh seeds; QA picks its own
H = 3600.0

# world -> (builder, verdict, shape or None)
TABLE = {
    "A cache tau 30 min (6 h)": (lambda s: worlds.cache(s, 1800, seconds=6 * 3600), "pass", "bounded"),
    "A cache tau 2 h (3 h run)": (lambda s: worlds.cache(s, 7200), "inconclusive", None),
    "B single step (at 2 h of 6 h)": (lambda s: worlds.step(s, seconds=6 * 3600, at=2 * 3600), "pass", "step"),
    "C 6 %/h under a sawtooth": (worlds.leak_under_sawtooth, "fail", None),
    "D 190 MB/h on 4 GB": (worlds.big_process_leak, "fail", None),
    "E 60 MB +4 MB/h": (worlds.small_helper, "pass", None),
    "G flat then 30 %/h": (worlds.late_leak, "fail", "late_onset"),
    "H staircase": (worlds.staircase, "fail", None),
    "J last 15 minutes": (worlds.last_minutes_growth, "inconclusive", None),
    "flat sawtooth 7 min": (worlds.flat_sawtooth, "pass", None),
    "flat": (worlds.flat, "pass", None),
    "step + 60 MB/h": (worlds.step_plus_leak, "fail", None),
    "80 MB/h under sd-20 noise": (worlds.noisy_leak, "fail", None),
    "accelerating": (worlds.accelerating, "fail", None),
}


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name", sorted(TABLE))
def test_growth_worlds(name: str, seed: int) -> None:
    build, verdict, shape = TABLE[name]
    g = series.growth(build(seed))
    assert g.verdict == verdict, f"{name}: {g.verdict} ({g.shape}): {g.reason}"
    if shape:
        assert g.shape == shape


@pytest.mark.parametrize("seed", SEEDS)
def test_leaks_that_must_never_pass(seed: int) -> None:
    for build in (worlds.flush_leak, worlds.accelerating, worlds.step_plus_leak, worlds.noisy_leak):
        assert series.growth(build(seed)).verdict in ("fail", "inconclusive"), build.__name__


@pytest.mark.parametrize("seed", SEEDS)
def test_the_long_sawtooth_never_fails(seed: int) -> None:
    g = series.growth(worlds.flat_sawtooth(seed, period_s=2400, amp=400))
    assert g.verdict in ("pass", "inconclusive")


ACCEPT = {"pass": {"pass"}, "fail": {"fail"}, "inconclusive": {"inconclusive"}, "any": {"pass", "inconclusive"}}


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("name", sorted(TABLE))
def test_growth_worlds_unaligned_phase(name: str, seed: int) -> None:
    """The same worlds with the sample grid shifted off the bucket grid: nothing may flip to the wrong side."""
    build, verdict, shape = TABLE[name]
    g = series.growth(worlds.unaligned(build(seed), seed))
    wanted = {verdict} | ({"inconclusive"} if "sawtooth" in name or name == "flat" else set())
    assert g.verdict in wanted, f"{name}: {g.verdict} ({g.shape}): {g.reason}"


# truth: leak worlds may fail or stay inconclusive, never pass; healthy ones never fail
LEAKS = {
    "N1 +200 MB/h in hourly steps": worlds.hourly_staircase,
    "N2 two steps of +300 MB": worlds.two_steps,
    "N3 80 MB/h under a 3 h wave": worlds.wave_over_leak,
    "N4 sqrt growth": worlds.sqrt_growth,
    "N8 55 MB/h under a 20 min sawtooth": worlds.leak_under_fast_sawtooth,
    "flush leak, net +100 MB/h": worlds.flush_leak,
}
HEALTHY = {
    "N5 a healthy 90 min, 400 MB cache cycle": worlds.cache_cycle,
    "N7 a slow release": worlds.slow_release,
    "flat sawtooth 40 min": lambda s: worlds.flat_sawtooth(s, period_s=2400, amp=400),
}


@pytest.mark.parametrize("name", sorted(LEAKS))
def test_staircases_and_long_period_leaks_never_pass(name: str) -> None:
    got = Counter(series.growth(worlds.unaligned(LEAKS[name](s), s)).verdict for s in range(5000, 5100))
    assert got["pass"] == 0, got


@pytest.mark.parametrize("name", sorted(HEALTHY))
def test_healthy_cycles_never_fail(name: str) -> None:
    got = Counter(series.growth(worlds.unaligned(HEALTHY[name](s), s)).verdict for s in range(5000, 5100))
    assert got["fail"] == 0, got


@pytest.mark.parametrize("period_min", [60, 75])
def test_a_cycle_the_run_cannot_average_out_is_named_periodic(period_min: int) -> None:
    got = [series.growth(worlds.sine_cycle(s, period_min)) for s in range(5000, 5100)]
    assert all(g.verdict == "inconclusive" and g.shape == "periodic" for g in got), Counter(
        (g.verdict, g.shape) for g in got
    )
    assert all("raise bucket_s" in g.reason for g in got)


@pytest.mark.parametrize("name", ["N1 +200 MB/h in hourly steps", "N2 two steps of +300 MB"])
def test_a_staircase_is_not_bounded(name: str) -> None:
    shapes = Counter(series.growth(LEAKS[name](s)).shape for s in range(5000, 5050))
    assert "bounded" not in shapes, shapes
    assert series.growth(worlds.cache(5000, 1800)).shape == "bounded"  # a filling cache still is


def test_healthy_cycles_with_varying_amplitude_never_fail() -> None:
    """A cycle whose peak changes each time is not growth: the means of a few cycles wander. Fitting them is only
    allowed to fail a phase with at least MIN_FAIL_CYCLES cycles (the interval of a 3-point slope is its smallest
    pair slope), and then only above the limit."""
    worlds_ = {
        "50 min, peaks 200-500": lambda s: worlds.random_cycles(s, 3000, 200, 500),
        "55 min, peaks 100-400": lambda s: worlds.random_cycles(s, 3300, 100, 400),
    }
    for name, build in worlds_.items():
        got = Counter(series.growth(build(s)).verdict for s in range(88000, 88300))
        assert got["fail"] == 0, (name, got)
    bimodal = Counter(series.growth(worlds.bimodal_cache(s)).verdict for s in range(70000, 71000))
    assert bimodal["fail"] == 0, bimodal


def test_the_cycle_fit_needs_five_cycles_and_a_lower_bound_above_the_limit() -> None:
    """Short cycles with drift below the limit: the fit of their means must not turn noise into a fail. The seeds are
    fixed, so this pins the measured count (9 of 1800 here; more with a lower bound of half the limit or 0)."""
    fails = 0
    for slope in (20, 30, 40):
        for period in (1200, 1500):
            fails += sum(
                series.growth(worlds.random_cycles(s, period, 50, 500, slope=slope)).verdict == "fail"
                for s in range(300)
            )
    assert fails <= 14, fails
    # and a real leak under a 30 minute cycle still fails
    assert all(
        series.growth(worlds.unaligned(worlds.leak_under_fast_sawtooth(s), s)).verdict == "fail"
        for s in range(5000, 5030)
    )


def test_a_long_cycle_is_named_periodic() -> None:
    g = series.growth(worlds.cache_cycle(5001))
    assert g.verdict == "inconclusive" and g.shape == "periodic"
    assert "raise bucket_s" in g.reason and g.min_run_s


def test_a_wave_over_a_leak_never_passes() -> None:
    """N3: a pass says "no leak" and needs evidence across the cycle. An 80 MB/h leak under a 3 h wave
    that cancels it over one window is inconclusive (periodic), never a pass."""
    got = Counter(series.growth(worlds.wave_over_leak(s)).verdict for s in range(5000, 5300))
    assert got["pass"] == 0, got
    cancelled = [series.growth(worlds.wave_over_leak(s)) for s in range(5000, 5300)]
    assert any(g.shape == "periodic" and "run at least 2 periods" in g.reason for g in cancelled)


def test_the_irregular_rule_needs_the_whole_phase_to_grow() -> None:
    """the second segment climbs steeply but the phase as a whole is flat: inconclusive, not a fail."""
    for seed in range(1, 21):
        g = series.growth(worlds.dip_then_rise(seed))
        assert g.verdict == "inconclusive" and "whole-phase" in g.reason, (seed, g.verdict, g.shape, g.reason)


def test_the_flat_sawtooth_is_rarely_called_still_growing() -> None:
    """TC-9(f): a last-3-floors tail rule would call a flat sawtooth "still growing" in more than a quarter of the
    runs. (Requiring evidence makes the sawtooth inconclusive for lack of evidence more often: another reason.)"""
    got = [series.growth(worlds.flat_sawtooth(s)) for s in range(9000, 9300)]
    assert not [g for g in got if g.verdict == "fail"]
    assert sum("last 6 floors" in g.reason for g in got) / 300 < 0.05


def test_a_leak_in_the_load_phase_is_judged_per_phase() -> None:
    """World M: the load phase leaks, the idle phase after it is flat. One phase's
    flat tail is never evidence that the other was bounded."""
    load, idle = worlds.stable_in_load_leak_in_idle(7)
    assert series.growth(load).verdict == "fail"
    assert series.growth(idle, warmup_s=120.0).verdict in ("pass", "inconclusive")


RANGES = (100, 9000, 20000, 40000, 55500, 777000)  # disjoint, 300 seeds each; the test draws from all of them


def test_rates_over_disjoint_ranges() -> None:
    """W (a mean-reverting wander, no drift) must almost never fail, in any range and pooled; W' (a pure random walk) is
    reported with a looser bound; A at tau = 2 h is inconclusive every time."""
    ar1 = {lo: Counter(series.growth(worlds.wander_ar1(s)).verdict for s in range(lo, lo + 300)) for lo in RANGES}
    walk = Counter(series.growth(worlds.wander_walk(s)).verdict for lo in RANGES for s in range(lo, lo + 60))
    two_h = Counter(series.growth(worlds.cache(s, 7200)).verdict for s in range(9000, 9300))
    pooled = sum(c["fail"] for c in ar1.values())
    assert pooled / (300 * len(RANGES)) < 0.01, ar1
    # The seeds are fixed, so these are pins on measured counts (4 of 1800 and 8 of 360), tight enough that
    # dropping the anti-wander test (8 and 23) or the lower-bound rule (11 and 10) shows.
    assert pooled <= 6, ar1
    assert max(c["fail"] for c in ar1.values()) <= 3, ar1  # no range is worse than 1 %
    assert walk["fail"] <= 14, walk  # W' is reported: a random walk cannot be told from a slow trend
    assert two_h["inconclusive"] == 300, two_h


def test_short_series_is_inconclusive() -> None:
    pts = worlds.flat(1, seconds=1500)
    g = series.growth(pts)
    assert g.verdict == "inconclusive" and g.shape == "short"
    assert g.min_run_s and g.min_run_s >= 900 + 6 * 300
    assert "Minimum run" in g.reason


def test_recycled_workers() -> None:
    f = series.pooled_workers(worlds.recycled_workers(3))
    assert f.verdict == "fail", f.reason
    assert series.pooled_workers(worlds.recycled_workers(3, instances=4)).verdict == "inconclusive"
    # F': a healthy worker that lazy-loads for its first five minutes
    assert series.pooled_workers(worlds.recycled_workers(3, lazy_to=400.0)).verdict == "pass"
    # Ft: task-scoped workers grow while they work; declared, they pass
    assert series.pooled_workers(worlds.task_scoped_workers(3), task_scoped=True).verdict == "pass"
    assert series.pooled_workers(worlds.task_scoped_workers(3)).verdict == "fail"  # undeclared, the same workers fail


@pytest.mark.parametrize("seed", SEEDS)
def test_spikes(seed: int) -> None:
    kw = {"abs_floor": 5.0}
    # MAD = 0 idle series with 0.1 to 0.6 % blips: nothing to report
    assert series.spikes(worlds.idle_cpu_with_blips(seed), **kw) == []
    # +20 KB on a flat RSS
    rss = [(i * 5.0, 500.0 + (0.02 if 100 < i < 103 else 0.0)) for i in range(720)]
    assert series.spikes(rss, abs_floor=64.0) == []
    # a planted 120-sample burst keeps its length (the baseline is frozen inside it)
    found = series.spikes(worlds.burst(seed), **kw)
    assert len(found) == 1 and abs(found[0].samples - 120) <= 2
    # a step lasting more than two windows is a level shift, once
    step = [(i * 5.0, 10.0 if i < 400 else 80.0) for i in range(1500)]
    shifts = series.spikes(step, **kw)
    assert len(shifts) == 1 and isinstance(shifts[0], series.LevelShift)


def test_clock_jump_is_not_cpu() -> None:
    """The wall clock steps back 4.9 s (VM resync); the interval is dropped, not turned into 500 %."""
    rows = []
    wall, mono, cpu = 1000.0, 0, 0.0
    for i in range(6):
        rows.append({"t": wall, "mono_ns": mono, "cpu_s": cpu})
        wall += 5.0
        mono += int(5e9)
        cpu += 0.25  # a true 5 %
        if i == 2:
            wall -= 4.9
    pts, dropped = series.cpu_rates(rows, 5.0)
    assert [r for _, r in dropped] == ["clock_jump"]
    assert pts and max(p for _, p in pts) == pytest.approx(5.0) and len(pts) == 4


def test_cpu_rates_drop_gaps_and_resets() -> None:
    rows = [
        {"t": 0.0, "mono_ns": 0, "cpu_s": 1.0},
        {"t": 5.0, "mono_ns": int(5e9), "cpu_s": 1.5},
        {"t": 60.0, "mono_ns": int(60e9), "cpu_s": 9.0},  # a gap: one interval cannot be told from 55 s of work
        {"t": 65.0, "mono_ns": int(65e9), "cpu_s": 0.1},  # a counter that went backwards
    ]
    pts, dropped = series.cpu_rates(rows, 5.0)
    assert len(pts) == 1 and [r for _, r in dropped] == ["gap", "counter_reset"]


def test_theil_sen_and_change_point() -> None:
    xs = list(range(20))
    slope, lo, hi = series.theil_sen(xs, [3.0 * x + (1 if x % 2 else -1) for x in xs])
    assert 2.9 < slope < 3.1 and lo <= slope <= hi
    assert series.change_point([0.0] * 6 + [10.0] * 8) == 6


def _passes(builds: dict, seeds: range) -> list:
    out = []
    for name, build in builds.items():
        for s in seeds:
            g = series.growth(build(s))
            if g.verdict == "pass":
                out.append((name, s, g))
    return out


def test_a_pass_has_an_upper_bound_below_every_limit() -> None:
    """a pass is a claim of "no leak" and needs the 95 % upper bound of the growth below the limit, not just a
    fail rule that did not fire. Over seeded samples of healthy worlds, every pass carries that bound."""
    builds = {
        "W": worlds.wander_ar1,
        "W walk": worlds.wander_walk,
        "flat sawtooth": worlds.flat_sawtooth,
        "flat": worlds.flat,
        "step": worlds.step,
        "cache 30 min": lambda s: worlds.cache(s, 1800),
        "small helper": worlds.small_helper,
        "slow release": worlds.slow_release,
        "random cycles": lambda s: worlds.random_cycles(s, 3000, 200, 500),
    }
    passes = _passes(builds, range(9000, 9150))
    assert len(passes) > 400  # the sample really does pass things
    for name, s, g in passes:
        assert g.upper_mb_per_h is not None and g.upper_mb_per_h < g.limit_mb_per_h, (
            name,
            s,
            g.upper_mb_per_h,
            g.reason,
        )


def test_a_real_leak_under_random_peak_cycles_never_passes() -> None:
    """70 and 100 MB/h under 25-45 minute cycles with random peaks passed 1.5-3 % of the time."""
    combos = [(25, 70, 100, 500), (36, 70, 100, 500), (36, 100, 300, 300), (45, 100, 100, 500)]
    for period_min, slope, lo, hi in combos:
        got = Counter(
            series.growth(worlds.random_cycles(s, period_min * 60, lo, hi, slope=slope)).verdict
            for s in range(92000, 92300)
        )
        assert got["pass"] == 0, (period_min, slope, lo, hi, got)


@pytest.mark.parametrize("phi", [0.8, 0.9, 0.95])
def test_the_upper_bound_holds_under_autocorrelated_noise(phi: float) -> None:
    """a 60 MB/h leak (20 % over the 50 MB/h limit) under persistent noise, 6 h phases. The interval a pass
    rests on is widened by the lag-1 autocorrelation of the floors (n_eff and a t quantile); the independent interval
    let it pass 2 % (phi 0.8), 6 % (0.9) and 10 % (0.95) of the time."""
    got = Counter(series.growth(worlds.ar_leak(s, 60.0, phi)).verdict for s in range(1700000, 1700300))
    assert got["pass"] <= 7, got  # 2.5 % of 300


def test_the_autocorrelation_widening_is_used_for_passes_only() -> None:
    xs = [i / 12 for i in range(60)]
    wander = [800.0 + 5.0 * x + (30.0 if (i // 10) % 2 else -30.0) for i, x in enumerate(xs)]  # persistent noise
    plain = series.theil_sen(xs, wander)
    robust = series.theil_sen(xs, wander, robust=True)
    assert robust[0] == plain[0] and robust[2] > plain[2] and robust[1] < plain[1]
    assert series.lag1_autocorrelation([1.0, 1.0, 1.0, 1.0, -1.0, -1.0, -1.0, -1.0]) > 0.4
    assert series.lag1_autocorrelation([1.0, -1.0] * 10) == 0.0  # negative correlation never narrows an interval


@pytest.mark.parametrize(("leaking", "releasing"), [(7, 3), (6, 4)])
def test_pooled_workers_need_evidence_to_pass(leaking: int, releasing: int) -> None:
    """a population whose median rate is 6 times the limit is never a pass (it is not a fail either:
    fewer than 80 % of the rates are positive)."""
    got = Counter(series.pooled_workers(worlds.mixed_workers(s, leaking, releasing)).verdict for s in range(300))
    assert got["pass"] == 0, got
    assert series.pooled_workers(worlds.mixed_workers(1, 8, 2)).verdict == "fail"


@pytest.mark.parametrize("minutes", [45, 50])
def test_short_phases_cannot_pass_a_leak(minutes: int) -> None:
    """6 or 7 floors give an upper bound made of a handful of pair slopes; a pass needs MIN_PASS_FLOORS."""
    got = Counter(series.growth(worlds.short_leak(s, 60.0, minutes)).verdict for s in range(300))
    assert got["pass"] == 0, got
    assert series.growth(worlds.flat(1, seconds=3000)).verdict == "inconclusive"


def test_a_phase_under_min_phase_s_cannot_pass_but_can_fail() -> None:
    """`min_phase_s` stops a pass on a short phase and leaves the fail rules alone."""
    g = series.growth(worlds.small_helper(5000), min_phase_s=21600.0)
    assert g.verdict == "inconclusive" and "short phase" in g.reason
    assert series.growth(worlds.small_helper(5000)).verdict == "pass"
    # the phase is as long as its marks say, not as long as its first and last sample span
    six_h = worlds.small_helper(5000, seconds=6 * H)
    assert six_h[-1][0] - six_h[0][0] < 21600.0
    assert series.growth(six_h, min_phase_s=21600.0).verdict == "inconclusive"
    assert series.growth(six_h, min_phase_s=21600.0, phase_s=21600.0).verdict == "pass"
    assert series.growth(worlds.big_process_leak(5000, seconds=3 * H), min_phase_s=21600.0).verdict == "fail"


def test_task_scoped_workers_need_evidence_to_pass() -> None:
    """The end values of 8 task-scoped workers rise 2 MB per instance under 25 MB of noise: the trend is below the
    limit but not shown to be, so it is not a pass (without the upper bound it passed 281 of 300)."""
    got = Counter(
        series.pooled_workers(worlds.noisy_task_scoped_workers(s, 2.0), task_scoped=True).verdict for s in range(300)
    )
    assert got["pass"] <= 6, got


def test_few_points_widen_the_interval_by_the_t_quantile() -> None:
    xs = [float(i) for i in range(10)]
    ys = [100.0 + 3.0 * (-1) ** i + 0.5 * i for i in range(10)]  # white-ish noise: no autocorrelation to estimate
    assert series.theil_sen(xs, ys, robust=True)[2] > series.theil_sen(xs, ys)[2]


@pytest.mark.parametrize("bucket_s", [1800.0, 2400.0])
def test_the_upper_bound_holds_at_a_large_bucket(bucket_s: float) -> None:
    """with `bucket_s` raised to a cycle period a 6 h phase has about 11 or 8 floors, too few to
    estimate the autocorrelation, and a real leak passed 4 to 7 % of the time. A pass needs 12 floors."""
    got = Counter(
        series.growth(worlds.ar_leak(s, 60.0, 0.8, sd=40.0, step_s=bucket_s), bucket_s=bucket_s).verdict
        for s in range(2210000, 2210300)
    )
    assert got["pass"] <= 7, got


@pytest.mark.parametrize("phi", [0.9, 0.95])
def test_the_upper_bound_holds_on_a_three_hour_phase_too(phi: float) -> None:
    """The widening is on the series (not the report's 6 h minimum): a 3 h phase gets the same protection."""
    got = Counter(series.growth(worlds.ar_leak(s, 60.0, phi, hours=3.0)).verdict for s in range(1700000, 1700300))
    assert got["pass"] <= 7, got


def test_a_step_or_a_cache_needs_twelve_floors_in_the_stretch_it_rests_on() -> None:
    """A cache filling over a 3 h phase has 11 floors in its last third; a step at 1 h of 3 h has 9 before it: both are
    inconclusive on 3 h (and pass on 6 h, see the table)."""
    assert series.growth(worlds.cache(5000, 1800)).verdict == "inconclusive"
    assert series.growth(worlds.step(5000)).verdict == "inconclusive"


def test_a_given_rho_is_used_by_every_bound() -> None:
    """The autocorrelation is estimated once (`_evidence_rho`) and handed to each bound; `theil_sen` uses it."""
    xs = [i / 12 for i in range(60)]
    ys = [800.0 + 5.0 * x + (3.0 if i % 2 else -3.0) for i, x in enumerate(xs)]
    none, zero, high = (series.theil_sen(xs, ys, robust=True, rho=r)[2] for r in (None, 0.0, 0.9))
    assert high > none and none == pytest.approx(zero, abs=1e-6) and high > zero
