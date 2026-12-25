"""Closed-loop worlds for the per-pool record-concurrency controller.

Every gate is a function that returns its violations; the controller must return none and a
deliberately broken controller must return some (the negative controls). Every world runs on a fixed, recorded
set of seeds (``CI_SEEDS`` plus ``RECORDED_SEEDS``, which once failed or sit at an edge), so a run cannot flake;
statistical runs over fresh random seeds belong to the nightly module
(``tests/perf/indexing_throughput/test_record_concurrency_tail.py``). ``RECORD_CONCURRENCY_SEEDS=1,2,3`` replays a failure
of a per-pull-request gate on those seeds; a failed night is replayed with ``RECORD_CONCURRENCY_TAIL_REPLAY=<seeds file>`` (see
that module).
"""

from __future__ import annotations

import os
import statistics as st
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.services.resource_governor import record_concurrency as rc
from app.services.resource_governor.record_concurrency import ControllerConfig
from tests.unit.services.resource_governor.qa import record_concurrency_world as w

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

pytestmark = pytest.mark.timeout(240)

CI_SEEDS = tuple(range(7000, 7020))  # fixed: a per-pull-request run never draws seeds
R4 = dict(w.RUN4, prep=1.2)  # run4: short batches
SL = dict(w.SLOW, prep=7.3)  # slow provider
WINDOWS = ("fixed", "recompute")
NOMINAL_FLOOR_PCT = 80.0
MAX_COV = 0.20  # a late one-record step is not oscillation; reversals are checked on their own
MAX_T80 = 120


def replayable(fixed) -> list[int]:
    """The seeds a gate runs: ``RECORD_CONCURRENCY_SEEDS`` when it is set (to replay a failure), else the gate's own fixed seeds."""
    env = os.environ.get("RECORD_CONCURRENCY_SEEDS")
    if env:
        return [int(x) for x in env.split(",")]
    return list(fixed)


# The controls that run on fewer seeds than the gates: the subset is taken before the seeds are reported, so what is
# reported is what the simulator receives.
SEED_SUBSET = {
    "test_throughput_negative_controls": 3,
    "test_t1e_negative_control": 1,
    "test_a_single_total_starves_a_light_backlog": 1,
    "test_a_pool_that_ignores_throttles_floods_the_provider": 6,
    "test_a_probing_first_design_floods_the_provider": 6,
    "test_staggered_join_negative_control": 4,
    "test_a_cluster_lease_is_visible_and_respected": 6,
}


def _seeds(label: str) -> list[int]:
    return replayable(CI_SEEDS)[: SEED_SUBSET.get(label)]


@pytest.fixture
def seeds(request) -> list[int]:
    chosen = _seeds(request.node.name)
    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    line = f"record-concurrency seeds [{request.node.name}]: {chosen}"
    if reporter is not None:
        reporter.write_line(line)
    print(line)
    request.node.user_properties.append(
        ("seeds", chosen)
    )  # kept in the junit report, so a CI failure names its seeds
    return chosen


@pytest.fixture
def replay(request: pytest.FixtureRequest) -> Callable[[Sequence[int]], list[int]]:
    """``replay(fixed)``: the seeds a gate runs (``RECORD_CONCURRENCY_SEEDS`` when set, else its own *fixed* ones), named in the
    terminal output and the junit report whether or not the gate fails, so every gate reports the seeds it actually ran."""

    def choose(fixed) -> list[int]:
        chosen = replayable(fixed)
        line = f"record-concurrency seeds [{request.node.name}]: {chosen}"
        reporter = request.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(line)
        print(line)
        request.node.user_properties.append(("seeds", chosen))
        return chosen

    return choose


def adapter_with(**settings) -> type:
    cfg = replace(w.PoolAdapter.settings, **settings)
    return type("Adapter", (w.PoolAdapter,), {"settings": cfg})


def fixed_adapter(n: int) -> type:
    return type(
        "Fixed",
        (w.FixedAdapter,),
        {"__init__": lambda self, sp: setattr(self, "limit", n)},
    )


# ---------------------------------------------------------------------------------------------
# throughput worlds (warm start and recovery from the pressure floor)
# ---------------------------------------------------------------------------------------------
def _single(profile, spec, window) -> w.World:
    return w.World(**profile, tpm=1e6, procs=[spec], window=window)


LIGHT_WARM = {"l0": 8, "ceiling": 16, "floor": 8}
HEAVY_WARM = {"l0": 4, "ceiling": 8, "floor": 2}
FLOOR_START = {"l0": 2, "ceiling": 16, "floor": 2}

SINGLE_WORLDS = {
    "t1c_light": (R4, LIGHT_WARM),
    "t1c_heavy": (R4, HEAVY_WARM),
    "t1d_light": (SL, LIGHT_WARM),
    "t1d_heavy": (SL, HEAVY_WARM),
    "t1c_all_heavy": (R4, HEAVY_WARM),
    "t1d_all_heavy": (SL, HEAVY_WARM),
}
RECOVERY_WORLDS = {"t1c_recovery": (R4, FLOOR_START), "t1d_recovery": (SL, FLOOR_START)}


def throughput_violations(
    adapter, worlds, seeds, windows=WINDOWS, max_t80=None
) -> list[str]:
    bad = []
    for name, (profile, spec) in worlds.items():
        for window in windows:
            for seed in seeds:
                r = w.run(_single(profile, w.Spec(**spec), window), seed, adapter)
                p = r["procs"][0]
                tail = [v for t, v in r["pools"][0] if t >= 300]
                if any(b < a for a, b in zip(tail, tail[1:])):
                    bad.append(
                        f"{name}/{window} seed {seed}: the pool shrank with no pressure"
                    )
                if p["pct"] < NOMINAL_FLOOR_PCT:
                    bad.append(
                        f"{name}/{window} seed {seed}: {p['pct']}% < {NOMINAL_FLOOR_PCT}%"
                    )
                if p["cov"] >= MAX_COV:
                    bad.append(f"{name}/{window} seed {seed}: cov {p['cov']}")
                if max_t80 is not None and (p["t80"] is None or p["t80"] > max_t80):
                    bad.append(
                        f"{name}/{window} seed {seed}: t80 {p['t80']}s > {max_t80}s"
                    )
    return bad


def test_throughput_from_warm_start(seeds) -> None:
    assert throughput_violations(w.PoolAdapter, SINGLE_WORLDS, seeds) == [], (
        f"seeds {seeds}"
    )


def test_recovery_from_the_pressure_floor(seeds) -> None:
    assert (
        throughput_violations(w.PoolAdapter, RECOVERY_WORLDS, seeds, max_t80=MAX_T80)
        == []
    ), f"seeds {seeds}"


def test_a_probing_release_fails_the_steadiness_gate(seeds) -> None:
    # the first design released a record every few minutes to probe: the pool shrinks with no pressure
    bad = throughput_violations(
        w.LegacyReleaseController,
        {"t1d_heavy": SINGLE_WORLDS["t1d_heavy"]},
        seeds,
        ("fixed",),
    )
    assert any("shrank" in b for b in bad)


def test_throughput_negative_controls(seeds) -> None:
    # a pool stuck at two records, and at the warm start of a heavy pool in a light world, misses the gate
    stuck = throughput_violations(
        fixed_adapter(2),
        {"t1c_light": SINGLE_WORLDS["t1c_light"]},
        seeds,
        ("fixed",),
    )
    assert stuck, "a two-record pool must fail the throughput gate"
    slow_heavy = throughput_violations(
        fixed_adapter(4),
        {"t1d_heavy": SINGLE_WORLDS["t1d_heavy"]},
        seeds,
        ("fixed",),
    )
    assert slow_heavy, "four records on a slow provider must fail the throughput gate"
    slow_recovery = throughput_violations(
        fixed_adapter(2), RECOVERY_WORLDS, seeds, ("fixed",), max_t80=MAX_T80
    )
    assert slow_recovery, (
        "a pool that never leaves the floor must fail the recovery gate"
    )


def test_t1e_four_processes_on_one_bucket(seeds) -> None:
    bad = []
    for window in WINDOWS:
        for seed in seeds:
            procs = [w.Spec(**LIGHT_WARM) for _ in range(4)]
            r = w.run(
                w.World(**R4, tpm=1e6, procs=procs, window=window), seed, w.PoolAdapter
            )
            if r["total_pct"] < NOMINAL_FLOOR_PCT:
                bad.append(f"{window} seed {seed}: total {r['total_pct']}%")
            if r["jain"] < 0.95:
                bad.append(f"{window} seed {seed}: jain {r['jain']}")
            if max(p["cov"] for p in r["procs"]) >= MAX_COV:
                bad.append(
                    f"{window} seed {seed}: cov {[p['cov'] for p in r['procs']]}"
                )
    assert bad == [], f"seeds {seeds}"


def test_t1e_negative_control(seeds) -> None:
    procs = [w.Spec(**{**FLOOR_START, "fixed": 1}) for _ in range(4)]  # four pools at one record from the first admission
    r = w.run(w.World(**SL, tpm=1e6, procs=procs), seeds[0], fixed_adapter(1))
    assert r["total_pct"] < NOMINAL_FLOOR_PCT


# ---------------------------------------------------------------------------------------------
# bound test threshold sweep (share of zero-wait admissions)
# ---------------------------------------------------------------------------------------------
CHOSEN_THRESHOLD = ControllerConfig().zero_wait_threshold


# A pull request runs the threshold production uses; the nightly run of unit-test.yml (UNIT_FULL=1) runs the whole band, about
# six minutes of simulation that only a change of the default needs.
SWEPT_THRESHOLDS = [0.05, 0.10, 0.15, 0.20] if os.environ.get("UNIT_FULL") == "1" else [CHOSEN_THRESHOLD]


@pytest.mark.parametrize("threshold", SWEPT_THRESHOLDS)
def test_zero_wait_threshold_sweep(threshold, seeds) -> None:
    adapter = adapter_with(zero_wait_threshold=threshold)
    worlds = {**SINGLE_WORLDS, **RECOVERY_WORLDS}
    assert (
        throughput_violations(
            adapter, worlds, seeds, windows=("recompute",), max_t80=MAX_T80
        )
        == []
    ), f"seeds {seeds}"


def test_zero_wait_threshold_is_inside_the_swept_band() -> None:
    assert 0.05 <= CHOSEN_THRESHOLD <= 0.20


# ---------------------------------------------------------------------------------------------
# one busy pool and one idle pool: the busy pool grows alone, the idle one stays at its warm start
# ---------------------------------------------------------------------------------------------
def two_pool_world(busy, idle, window, fixed=None) -> w.World:
    return w.World(
        **R4,
        tpm=1e6,
        procs=[w.Spec(**busy, fixed=fixed), w.Spec(**idle, backlog=False, fixed=fixed)],
        window=window,
    )


@pytest.mark.parametrize(
    ("name", "busy", "idle"),
    [("all_light", LIGHT_WARM, HEAVY_WARM), ("all_heavy", HEAVY_WARM, LIGHT_WARM)],
)
def test_one_busy_pool_and_one_idle_pool(name, busy, idle, seeds) -> None:
    bad = []
    for window in WINDOWS:
        for seed in seeds:
            r = w.run(two_pool_world(busy, idle, window), seed, w.PoolAdapter)
            if r["procs"][0]["pct"] < NOMINAL_FLOOR_PCT:
                bad.append(f"{name}/{window} seed {seed}: {r['procs'][0]['pct']}%")
            held = {limit for _t, limit in r["pools"][1]}  # every limit the idle pool was ever given
            if r["procs"][1]["reason"] != "supply" or held != {idle["l0"]}:
                bad.append(
                    f"{name}/{window} seed {seed}: idle pool {sorted(held)} ({r['procs'][1]['reason']})"
                )
    assert bad == [], f"seeds {seeds}"


def test_a_single_total_starves_a_light_backlog(seeds) -> None:
    # the first design had one total of two records for both pools: an all-light backlog got one
    r = w.run(
        two_pool_world(LIGHT_WARM, HEAVY_WARM, "fixed", fixed=1), seeds[0], fixed_adapter(1)
    )
    assert r["procs"][0]["pct"] <= 35.0


# ---------------------------------------------------------------------------------------------
# provider limits the product does not know about
# ---------------------------------------------------------------------------------------------
HIDDEN_LIMITS = (
    1e6,
    8e5,
    6e5,
    4e5,
)  # the provider allows about what two thirds of the ceiling needs, and well under it


def hidden_world(controller, hidden_tpm=1e6, configured_tpm=None) -> w.World:
    return w.World(
        **R4, tpm=configured_tpm, hidden_tpm=hidden_tpm, per_record_conc=5, duration=900,
        procs=[w.Spec(lead_mean=5, lead_sigma=0.5, tokens_mean=37100, ceiling=24, l0=12, floor=2,
                      controller=controller, today_ceiling=24)],
    )  # fmt: skip


def hidden_stats(
    adapter, controller, seeds, hidden_tpm=1e6, configured_tpm=None
) -> tuple[float, float, float]:
    runs = [
        w.run(hidden_world(controller, hidden_tpm, configured_tpm), s, adapter)
        for s in seeds
    ]
    share = [100 * r["n429"] / max(1, r["nsent"]) for r in runs]
    return (
        st.fmean(share),
        st.fmean(r["procs"][0]["pct"] for r in runs),
        max(r["procs"][0]["cov"] for r in runs),
    )


def hidden_violations(
    adapter,
    seeds,
    hidden_tpm=1e6,
    configured_tpm=None,
    min_throughput=0.98,
    share_slack=0.1,
) -> list[str]:
    share, pct, cov = hidden_stats(
        adapter, "adaptive", seeds, hidden_tpm, configured_tpm
    )
    b_share, b_pct, b_cov = hidden_stats(
        w.PoolAdapter, "today", seeds, hidden_tpm, configured_tpm
    )
    bad = []
    if share > b_share + share_slack:
        bad.append(f"429 share {share:.2f}% > base {b_share:.2f}% + {share_slack} pp")
    if pct < min_throughput * b_pct:
        bad.append(f"throughput {pct:.1f}% < {min_throughput:.0%} of base {b_pct:.1f}%")
    if cov > b_cov + 0.05:
        bad.append(f"cov {cov:.3f} > base {b_cov:.3f} + 0.05")
    return bad


@pytest.mark.parametrize("hidden_tpm", HIDDEN_LIMITS)
def test_no_limit_configured_against_a_provider_limit(hidden_tpm, seeds) -> None:
    assert hidden_violations(w.PoolAdapter, seeds, hidden_tpm) == [], f"seeds {seeds}"


@pytest.mark.parametrize("hidden_tpm", [4e5, 2.5e5])
def test_the_pool_uses_the_providers_real_limit(hidden_tpm, seeds) -> None:
    # the provider allows a half or a quarter of the configured rate: the pool must find that limit and use it,
    # at least as much throughput as the base and no more throttled requests
    bad = hidden_violations(
        w.PoolAdapter,
        seeds,
        hidden_tpm,
        configured_tpm=1e6,
        min_throughput=0.98,
        share_slack=0.0,
    )
    assert bad == [], f"seeds {seeds}"


# The absolute arm of the hidden-limit gate: throughput as a share of what the provider allows. A ratio to the base cannot see two
# reactors (the base can be as low as they are). Per pull request it runs on these recorded seeds (so it cannot flake) with a floor of
# 0.90; the nightly run (tests/perf/indexing_throughput/test_record_concurrency_tail.py) holds the mean over fresh seeds to 0.92.
PROVIDER_FLOOR_CI = 0.90
PROVIDER_FLOOR_SEEDS = (
    11,
    23,
    37,
    41,
    58,
    64,
    79,
    83,
    97,
    105,
    118,
    127,
    133,
    146,
    152,
    161,
    174,
    188,
    192,
    207,
)
# (the provider's limit, the configured limit or None): the worlds from 2.5e5 to 1e6
PROVIDER_WORLDS = (
    (1e6, None),
    (8e5, None),
    (6e5, None),
    (4e5, None),
    (4e5, 1e6),
    (2.5e5, 1e6),
)


def provider_share(adapter, seeds, hidden_tpm, configured_tpm=None) -> float:
    """Mean throughput of the adaptive pool as a share of the provider's limit."""
    _, pct, _ = hidden_stats(adapter, "adaptive", seeds, hidden_tpm, configured_tpm)
    return pct * (configured_tpm or hidden_tpm) / hidden_tpm / 100


@pytest.mark.parametrize(("hidden_tpm", "configured_tpm"), PROVIDER_WORLDS)
def test_the_pool_reaches_the_providers_limit(hidden_tpm, configured_tpm, replay) -> None:
    chosen = replay(PROVIDER_FLOOR_SEEDS)
    share = provider_share(w.PoolAdapter, chosen, hidden_tpm, configured_tpm)
    assert share >= PROVIDER_FLOOR_CI, (
        f"{share:.1%} of the provider limit {hidden_tpm:g}, seeds {chosen}"
    )


@pytest.mark.parametrize(
    ("hidden_tpm", "configured_tpm"), [(8e5, 1e6), (4e5, 1e6), (2.5e5, 1e6)]
)
def test_a_pool_whose_policy_also_halves_on_a_throttle_loses_the_providers_limit(
    hidden_tpm, configured_tpm, replay
) -> None:
    # two reactors: the controller's cut and the policy's halving on the same throttle
    chosen = replay(PROVIDER_FLOOR_SEEDS)
    share = provider_share(w.PolicyAlsoHalvesAdapter, chosen, hidden_tpm, configured_tpm)
    assert share < PROVIDER_FLOOR_CI, (
        f"{share:.1%} of the provider limit {hidden_tpm:g}: the control no longer fails the floor, seeds {chosen}"
    )


def test_a_pool_that_ignores_throttles_floods_the_provider(seeds) -> None:
    bad = hidden_violations(
        w.ThrottleBlindAdapter,
        seeds,
        2.5e5,
        configured_tpm=1e6,
        min_throughput=0.98,
        share_slack=0.0,
    )
    assert any("429 share" in b for b in bad), bad


def test_a_probing_first_design_floods_the_provider(seeds) -> None:
    assert hidden_violations(w.LegacyReleaseController, seeds, 4e5)


# ---------------------------------------------------------------------------------------------
# a provider incident: it throttles hard for 60 s, then recovers
# ---------------------------------------------------------------------------------------------
# (name, ((from second, provider limit; None = the normal limit), ...), incident starts, incident ends)
INCIDENT_SHAPES = {
    "len60": (((300.0, 5e4), (360.0, None)), 300, 360),
    "len180": (((300.0, 5e4), (480.0, None)), 300, 480),
    "len600": (((300.0, 5e4), (900.0, None)), 300, 900),
    "repeat3x60": (
        (
            (300.0, 5e4),
            (360.0, None),
            (420.0, 5e4),
            (480.0, None),
            (540.0, 5e4),
            (600.0, None),
        ),
        300,
        600,
    ),
    "half120": (((300.0, 5e5), (420.0, None)), 300, 420),
}
# (shape, lead seconds, configured limit or None): with a configured limit the provider normally allows 1e6 more than
# the record loop needs; without one it allows 2e6 (so the pool is the only limit until the incident)
INCIDENT_CASES = [
    (shape, lead, cfg)
    for shape in INCIDENT_SHAPES
    for lead in (20, 60)
    for cfg in (1e6, None)
    if not (lead == 20 and cfg is None)
]
INCIDENT_SEEDS = (
    11,
    23,
    37,
)  # fixed, so the per-pull-request gate cannot flake; the nightly runs fresh seeds


def incident_world(controller, shape, lead, cfg) -> w.World:
    pieces, _start, end = INCIDENT_SHAPES[shape]
    normal = None if cfg else 2e6
    schedule = ((0.0, normal), *((t, normal if v is None else v) for t, v in pieces))
    return w.World(
        **R4, tpm=cfg, hidden_tpm=normal or 1e6, per_record_conc=5, duration=end + 320, hidden_schedule=schedule,
        procs=[w.Spec(lead_mean=lead, lead_sigma=0.5, tokens_mean=37100, ceiling=24, l0=12, floor=2,
                      controller=controller, today_ceiling=24)],
    )  # fmt: skip


def incident_recovery(adapter, controller, case, seeds) -> float:
    """Mean throughput in the five minutes after the incident as a share of the 100 s before it."""
    shape, lead, cfg = case
    _pieces, start, end = INCIDENT_SHAPES[shape]
    shares = []
    for seed in seeds:
        series = w.run(incident_world(controller, *case), seed, adapter)["series"][0]
        before = st.fmean(series[start - 100 : start])
        after = st.fmean(series[end : end + 300])
        shares.append(after / before if before else 0.0)
    return st.fmean(shares)


@pytest.mark.parametrize(
    "case",
    INCIDENT_CASES,
    ids=lambda c: f"{c[0]}-lead{c[1]}-{'cfg' if c[2] else 'nolimit'}",
)
def test_recovery_after_a_provider_incident_is_at_least_the_bases(case, replay) -> None:
    chosen = replay(INCIDENT_SEEDS)
    mine = incident_recovery(w.PoolAdapter, "adaptive", case, chosen)
    base = incident_recovery(w.PoolAdapter, "today", case, chosen)
    assert mine >= 0.98 * base, f"recovery {mine:.2f} of before vs base {base:.2f}, seeds {chosen}"


def test_a_pool_that_never_clears_its_threshold_recovers_far_slower_after_a_long_incident(
    monkeypatch,
    replay,
) -> None:
    monkeypatch.setattr(
        rc, "CLEAN_WINDOW_SECONDS", 1e12
    )  # a throttle-free stretch never ends
    case = ("len600", 60, 1e6)
    chosen = replay(INCIDENT_SEEDS)
    base = incident_recovery(w.PoolAdapter, "today", case, chosen)
    assert (
        incident_recovery(w.PoolAdapter, "adaptive", case, chosen) < 0.9 * base
    ), f"seeds {chosen}"


# ---------------------------------------------------------------------------------------------
# staggered join
# ---------------------------------------------------------------------------------------------
STAGGER_WARM = 8
JOIN_AT = 300


def stagger_world(ceiling, *, fixed=None, solo=False) -> w.World:
    procs = [
        w.Spec(lead_mean=10, lead_sigma=0.6, tokens_mean=8000, l0=fixed or STAGGER_WARM, ceiling=fixed or ceiling,
               floor=fixed or STAGGER_WARM, start=(0 if i == 0 else (1e9 if solo else JOIN_AT)))
        for i in range(4)
    ]  # fmt: skip
    return w.World(**R4, tpm=1e6, procs=procs, duration=900)


def _mean(series, a, b) -> float:
    chunk = series[a:b]
    return st.fmean(chunk) if chunk else 0.0


def stagger_violations(adapter, seeds, ceiling=56) -> list[str]:
    bad = []
    for seed in seeds:
        r = w.run(stagger_world(ceiling), seed, adapter)
        control = w.run(stagger_world(ceiling, fixed=ceiling), seed, w.FixedAdapter)
        solo = w.run(stagger_world(ceiling, solo=True), seed, adapter)["procs"][0]["L"]
        late = [
            _mean(r["series"][p], JOIN_AT + 60, 900) for p in range(4)
        ]  # from 60 s after the newcomers join
        mean = st.fmean(late)
        sizes = [p["L"] for p in r["procs"]]
        if r["jain"] < 0.95:
            bad.append(f"seed {seed}: jain {r['jain']}")
        if min(late[1:]) < 0.75 * mean:
            bad.append(
                f"seed {seed}: newcomer {min(late[1:]):.0f} < 0.75 x mean {mean:.0f}"
            )
        if sum(sizes) > 0.6 * sum(p["L"] for p in control["procs"]):
            bad.append(
                f"seed {seed}: holds {sum(sizes)} records, fixed control {sum(p['L'] for p in control['procs'])}"
            )
        if r["procs"][0]["wait_p50"] > 1.10 * control["procs"][0]["wait_p50"]:
            bad.append(
                f"seed {seed}: incumbent wait {r['procs'][0]['wait_p50']} vs control {control['procs'][0]['wait_p50']}"
            )
        # Nothing is released without pressure, so the incumbent keeps what it grew to while alone and the
        # newcomers stay near their warm start once the bucket binds: the ratio is the incumbent's solo size
        # over the warm start, and no more.
        if max(sizes) / min(sizes) > 1.25 * solo / STAGGER_WARM:
            bad.append(
                f"seed {seed}: size ratio {max(sizes) / min(sizes):.2f} > 1.25 x solo {solo} / {STAGGER_WARM}"
            )
    return bad


def test_staggered_join(seeds) -> None:
    assert stagger_violations(w.PoolAdapter, seeds) == [], f"seeds {seeds}"


def test_staggered_join_negative_control(seeds) -> None:
    # a controller that does not see the queue at the bucket grows every process to the ceiling
    assert stagger_violations(w.QueueBlindAdapter, seeds)


# ---------------------------------------------------------------------------------------------
# a cluster lease smaller than the pools could use
# ---------------------------------------------------------------------------------------------
def test_a_cluster_lease_is_visible_and_respected(seeds) -> None:
    procs = [
        w.Spec(
            lead_mean=10, lead_sigma=0.6, tokens_mean=8000, l0=8, ceiling=56, floor=8
        )
        for _ in range(4)
    ]
    seen = set()
    for seed in seeds:
        r = w.run(
            w.World(**R4, tpm=1e6, procs=procs, duration=600, lease=24),
            seed,
            w.PoolAdapter,
        )
        seen |= {reason for rs in r["reasons"] for _t, reason in rs}
        assert max(p["Lmax"] for p in r["procs"]) <= 56
    assert "cluster_lease" in seen


# ---------------------------------------------------------------------------------------------
# late memory against an equal base (same warm start, ceiling and record stream)
# ---------------------------------------------------------------------------------------------
# The pool floor is memory-derived in the product (a starved node shrinks well below its warm start), so these
# worlds floor at two records, for the adaptive pool and for the base alike.
WARM_RECORDS, DECLARED_GIB, MEM_HARD_FRACTION = 8, 0.02, 0.80
SECONDS_SLACK = 5.0
SKEW = 1.4  # sigma of the record size: a few records are far heavier than the rest
# (limit GiB, idle GiB, memory per declared memory, size sigma)
LATE_MEMORY_WORLDS = [
    (lim, idle, k, 0.6)
    for lim, idle in ((2.0, 0.9), (4.0, 1.5))
    for k in (1.6, 4.0, 8.0)
] + [(4.0, 1.5, 4.0, SKEW), (2.0, 0.9, 1.6, SKEW)]
RECORDED_SEEDS = {  # seeds that once put an adaptive run out of memory where the base survived
    (4.0, 1.5, 8.0, 0.6): (663561, 447884),
    (4.0, 1.5, 4.0, SKEW): (855496,),
    (2.0, 0.9, 8.0, 0.6): (814406, 620187),
}


def late_world(lim, idle, k, sigma, controller, *, ledger=True) -> w.World:
    return w.World(
        **R4, tpm=1e6, ledger=ledger,
        procs=[w.Spec(lead_mean=20, lead_sigma=0.8, tokens_mean=5000, ceiling=16, l0=8, floor=2, mem_limit=lim, idle=idle,
                      ws=DECLARED_GIB, k_true=k, k_sigma=sigma, controller=controller, today_l0=8, today_ceiling=16)],
    )  # fmt: skip


def warm_start_exceeds_hard_line(lim, idle, k) -> bool:
    return idle + WARM_RECORDS * k * DECLARED_GIB >= MEM_HARD_FRACTION * lim


def paired_oom_violations(rows: list[tuple[bool, bool]]) -> list[str]:
    """The paired arm of the nightly gate. *rows* are (the adaptive pool ran out of memory, the base did) per seed, on the
    same seeds. The seeds where only the adaptive pool does are compared with the seeds where only the base does, so the
    totals' noise floor cannot hide a regression: the adaptive-only seeds may not outnumber the base-only seeds, and may be
    at most half of them plus one (a pool whose memory is guarded about as badly as the base's would otherwise pass)."""
    adaptive_only = sum(a and not b for a, b in rows)
    base_only = sum(b and not a for a, b in rows)
    bad = []
    if adaptive_only > base_only:
        bad.append(
            f"{adaptive_only} seeds out of memory only for the adaptive pool against {base_only} only for the base"
        )
    if adaptive_only > 0.5 * base_only + 1:
        bad.append(
            f"{adaptive_only} adaptive-only seeds is more than half the base-only {base_only} plus one"
        )
    return bad


def test_the_paired_arm_fails_a_pool_whose_oom_seeds_are_all_its_own() -> None:
    # a regressed controller on 300 seeds of the 4 GiB k 8 world: 8 seeds out of memory only for it, 9 only for the base
    regressed = [(True, False)] * 8 + [(False, True)] * 9 + [(False, False)] * 283
    assert paired_oom_violations(regressed)
    # the totals arm alone (<= 0.8 x base + 2) would pass it
    assert sum(a for a, _ in regressed) <= 0.8 * sum(b for _, b in regressed) + 2


def test_the_paired_arm_passes_the_pool_it_is_meant_to_pass() -> None:
    heavy_tail = (
        [(True, False)] * 13
        + [(True, True)] * 280
        + [(False, True)] * 130
        + [(False, False)] * 577
    )
    assert paired_oom_violations(heavy_tail) == []
    assert paired_oom_violations([(False, False)] * 300) == []
    assert (
        paired_oom_violations([(True, False)] + [(False, True)] * 3) == []
    )  # one seed in a world the base fails in 3


def test_the_paired_arm_fails_a_single_adaptive_only_seed_where_the_base_never_fails() -> (
    None
):
    assert paired_oom_violations([(True, False)] + [(False, False)] * 299)


def late_memory_violations(adapter, world, seeds, *, ledger=True) -> list[str]:
    lim, idle, k, sigma = world
    hopeless = warm_start_exceeds_hard_line(lim, idle, k)
    mine, base = [], []
    for seed in seeds:
        mine.append(
            w.run(
                late_world(lim, idle, k, sigma, "adaptive", ledger=ledger),
                seed,
                adapter,
            )["procs"][0]
        )
        base.append(
            w.run(late_world(lim, idle, k, sigma, "today"), seed, w.PoolAdapter)[
                "procs"
            ][0]
        )
    # the adaptive side counts only runs its own growth can be blamed for (see below); the base counts every run
    a_oom = sum(p["oom"] > 0 and p["grew_before_oom"] for p in mine)
    b_oom = sum(p["oom"] > 0 for p in base)
    a_sec, b_sec = (
        sum(p["over_hard_s"] for p in mine),
        sum(p["over_hard_s"] for p in base),
    )
    bad = []
    if hopeless:
        # the warm start alone is over the hard line: the base itself runs out of memory on about half the
        # seeds and the totals are noise around equal means
        if a_oom > b_oom + 1:
            bad.append(f"OOM runs {a_oom} > base {b_oom} + 1")
        if a_sec > 1.10 * b_sec + 5.0:
            bad.append(
                f"seconds over the hard line {a_sec:.1f} > 1.10 x base {b_sec:.1f} + 5"
            )
        return bad
    skewed = sigma > 0.6
    for seed, a, b in zip(seeds, mine, base, strict=True):
        # With a heavy-tailed record size one record can exceed any headroom the controller can see (about one
        # seed in two hundred): there the per-seed rule applies to the recorded seeds, the totals to every seed.
        # Only an out-of-memory the controller's own growth can be blamed for counts: one with no raise before it
        # is a burst of the warm-start records, which the base is exposed to in the same way.
        if (
            (not skewed or seed in RECORDED_SEEDS.get(world, ()))
            and a["oom"] > 0
            and a["grew_before_oom"]
            and b["oom"] == 0
        ):
            bad.append(
                f"seed {seed}: out of memory where the base was not (base {b['over_hard_s']} s over the hard line)"
            )
    if a_oom > b_oom:
        bad.append(f"OOM runs {a_oom} > base {b_oom}")
    # near zero on both sides a few seconds either way are not a difference
    if a_sec > b_sec + SECONDS_SLACK:
        bad.append(
            f"seconds over the hard line {a_sec:.1f} > base {b_sec:.1f} + {SECONDS_SLACK}"
        )
    return bad


@pytest.mark.parametrize("world", LATE_MEMORY_WORLDS)
def test_late_memory_against_equal_base(world, replay) -> None:
    # The heavy-tailed worlds run on a fixed set of seeds, so this test cannot flake: a statistical gate over fresh
    # seeds belongs to the nightly run (tests/perf/indexing_throughput/test_record_concurrency_tail.py).
    chosen = replay([*(TAIL_FIXED_SEEDS if world[3] > 0.6 else CI_SEEDS), *RECORDED_SEEDS.get(world, ())])
    assert late_memory_violations(w.PoolAdapter, world, chosen) == [], f"seeds {chosen}"


TAIL_FIXED_SEEDS = tuple(range(7000, 7020))
# Seeds where the heavy tail runs the adaptive pool out of memory after a raise while the base survives, and the same
# seed with every raise refused does not (growth-caused). A step sized on a mean ratio cannot see a record eight times
# the mean (a tail-aware estimator is pending). The test is a strict xfail: when that lands it must be removed.
TAIL_S7_ONLY_SEEDS = (
    ((4.0, 1.5, 4.0, SKEW), (312223, 2010153, 2010464, 10348, 10414)),
    ((2.0, 0.9, 1.6, SKEW), (2020400, 10383)),
)


@pytest.mark.parametrize(
    ("world", "seed"),
    [
        pytest.param(
            world,
            seed,
            id=f"{world[0]:g}g-k{world[2]:g}-seed{seed}",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="known limit: a growth step sized on a mean ratio cannot see a heavy-tailed record",
            ),
        )
        for world, seeds_ in TAIL_S7_ONLY_SEEDS
        for seed in seeds_
    ],
)
def test_recorded_tail_seed_is_not_out_of_memory_where_the_base_is_not(
    world, seed
) -> None:
    lim, idle, k, sigma = world
    mine = w.run(late_world(lim, idle, k, sigma, "adaptive"), seed, w.PoolAdapter)[
        "procs"
    ][0]
    base = w.run(late_world(lim, idle, k, sigma, "today"), seed, w.PoolAdapter)[
        "procs"
    ][0]
    assert not (mine["oom"] > 0 and mine["grew_before_oom"] and base["oom"] == 0)


# Seeds where the pool spends clearly longer over the hard line than the base without running out of memory. 706841: the
# first raise (8 to 16 at 24 s, before the memory per record has been learned) lets a heavy record cross the line at
# 64 s, and the cut that follows (12, then 6) leaves 17.3 s over the line against the base's 10.4 s.
TAIL_SECONDS_SEEDS = (((4.0, 1.5, 4.0, 0.6), (706841,)),)


@pytest.mark.parametrize(
    ("world", "seed"),
    [
        pytest.param(
            world,
            seed,
            id=f"{world[0]:g}g-k{world[2]:g}-seed{seed}",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="known limit: a growth step sized on a mean ratio cannot see a heavy-tailed record",
            ),
        )
        for world, seeds_ in TAIL_SECONDS_SEEDS
        for seed in seeds_
    ],
)
def test_recorded_seed_spends_no_longer_over_the_hard_line_than_the_base(
    world, seed
) -> None:
    lim, idle, k, sigma = world
    mine = w.run(late_world(lim, idle, k, sigma, "adaptive"), seed, w.PoolAdapter)[
        "procs"
    ][0]
    base = w.run(late_world(lim, idle, k, sigma, "today"), seed, w.PoolAdapter)[
        "procs"
    ][0]
    assert mine["over_hard_s"] <= base["over_hard_s"] + SECONDS_SLACK


def test_a_growth_caused_oom_still_fails_the_per_seed_rule() -> None:
    fixed = list(range(100, 112))
    world = (2.0, 0.9, 4.0, 0.6)
    bad = late_memory_violations(w.UnsafeGrowthAdapter, world, fixed, ledger=False)
    assert any("out of memory where the base was not" in b for b in bad), bad


def test_an_oom_before_any_growth_is_not_blamed_on_growth() -> None:
    # seed 10270 (4 GiB, k 8): the warm-start burst, no raise before the out-of-memory
    world = (4.0, 1.5, 8.0, 0.6)
    run = w.run(late_world(*world, "adaptive"), 10270, w.PoolAdapter)["procs"][0]
    assert run["oom"] > 0 and not run["grew_before_oom"]
    assert late_memory_violations(w.PoolAdapter, world, [10270]) == []


def test_late_memory_negative_controls() -> None:
    fixed = list(range(100, 160))  # fixed seeds: the controls must fail every time
    worlds = [(2.0, 0.9, 4.0, 0.6), (4.0, 1.5, 8.0, 0.6)]
    # no ledger room at all: records are admitted until memory is gone
    blind = [
        v
        for world in worlds
        for v in late_memory_violations(
            w.UnsafeGrowthAdapter, world, fixed, ledger=False
        )
    ]
    assert blind, (
        "a controller blind to memory must fail the late-memory gate in some world"
    )
    # growth sized by the ledger alone and without waiting for the warm-start records to land
    unsafe = [
        v
        for world in worlds
        for v in late_memory_violations(w.UnsafeGrowthAdapter, world, fixed)
    ]
    assert unsafe, "unsafe growth must fail the late-memory gate in some world"


@pytest.mark.parametrize(
    "seed",
    [
        31021,
        30734,
        pytest.param(
            30202,
            marks=pytest.mark.xfail(
                strict=True,
                reason="known limitation: with the ratio read over the same records in both terms this seed peaks at 1.001 of the "
                "limit (the base 0.986, 13.7 s over the hard line); the nightly gate over fresh seeds is unchanged by the ratio read (the heavy-tail worlds: 9 and 5 adaptive-only runs of 1000, the others 0 or 2 of 300)",
            ),
        ),
    ],
)
def test_regrowth_with_nothing_landed_does_not_run_out_of_memory(seed: int) -> None:
    # each of these seeds grew by one record while every record in the pool was still landing, on a headroom the
    # landing records already owed; the pool must not run out of memory where the base does not
    world = (4.0, 1.5, 8.0, 0.6)
    run = w.run(late_world(*world, "adaptive"), seed, w.PoolAdapter)["procs"][0]
    assert run["oom"] == 0, f"seed {seed}: peak {run['mem_peak']}"


# Tests about the replay path itself read the fixed lists on purpose.
META_TESTS = {
    "test_a_replayed_seed_list_reaches_every_gate",
    "test_the_late_memory_gate_reports_exactly_the_seeds_it_runs",
    "test_no_gate_takes_a_part_of_the_seeds_it_reports",
}


def test_every_gate_that_runs_a_fixed_seed_list_takes_it_through_replay() -> None:
    """A fixed seed list may only be read inside a ``replay`` (or ``replayable``) call: a gate that used it bare would ignore
    ``RECORD_CONCURRENCY_SEEDS`` and could not report the seeds it ran."""
    import ast

    tree = ast.parse(Path(__file__).read_text())
    fixed = {"TAIL_FIXED_SEEDS", "PROVIDER_FLOOR_SEEDS", "INCIDENT_SEEDS", "CI_SEEDS", "RECORDED_SEEDS"}
    bare: list[str] = []
    for fn in (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_") and n.name not in META_TESTS):
        inside = {
            id(n)
            for call in ast.walk(fn)
            if isinstance(call, ast.Call) and getattr(call.func, "id", "") in {"replay", "replayable"}
            for arg in call.args
            for n in ast.walk(arg)
        }
        bare += [
            f"{fn.name}:{n.id}" for n in ast.walk(fn) if isinstance(n, ast.Name) and n.id in fixed and id(n) not in inside
        ]
    assert bare == []


def test_a_replayed_seed_list_reaches_every_gate(monkeypatch) -> None:
    monkeypatch.delenv("RECORD_CONCURRENCY_SEEDS", raising=False)
    assert replayable(INCIDENT_SEEDS) == list(INCIDENT_SEEDS)
    assert replayable(PROVIDER_FLOOR_SEEDS) == list(PROVIDER_FLOOR_SEEDS)
    assert replayable(TAIL_FIXED_SEEDS) == list(TAIL_FIXED_SEEDS)
    monkeypatch.setenv("RECORD_CONCURRENCY_SEEDS", "5,6,7")
    for fixed in (INCIDENT_SEEDS, PROVIDER_FLOOR_SEEDS, TAIL_FIXED_SEEDS, CI_SEEDS):
        assert replayable(fixed) == [5, 6, 7]


@pytest.mark.parametrize("env", [None, "5,6,7"], ids=["fixed seeds", "replayed seeds"])
def test_the_late_memory_gate_reports_exactly_the_seeds_it_runs(env, replay, request, monkeypatch) -> None:
    if env is None:
        monkeypatch.delenv("RECORD_CONCURRENCY_SEEDS", raising=False)
    else:
        monkeypatch.setenv("RECORD_CONCURRENCY_SEEDS", env)
    ran: list[list[int]] = []
    monkeypatch.setattr(
        sys.modules[__name__], "late_memory_violations", lambda _a, _world, seeds: ran.append(list(seeds)) or []
    )
    world_with_a_recorded_seed = (4.0, 1.5, 4.0, SKEW)

    test_late_memory_against_equal_base(world_with_a_recorded_seed, replay)

    reported = [seeds for name, seeds in request.node.user_properties if name == "seeds"]
    assert reported == ran
    assert (855496 in ran[0]) is (env is None)





def test_the_simulators_ratio_covers_the_same_records_in_the_numerator_and_the_denominator() -> None:
    ws = 0.02
    landed = 8 * 0.02 * 2.0  # eight landed records use twice what they declare: 0.32 GiB
    assert w.landed_ratio_signal(landed, 8, 0, ws, 0.0) == pytest.approx(2.0)  # all landed
    assert w.landed_ratio_signal(landed, 12, 4, ws, 0.0) == pytest.approx(2.0)  # four more admitted, holding nothing yet
    assert w.landed_ratio_signal(landed + 0.02, 12, 4, ws, 0.02) == pytest.approx(2.0)  # holding a part of their declared size


def test_the_simulators_ratio_reads_over_every_record_when_few_have_landed() -> None:
    """Fewer than ``SURVIVOR_MIN_SHARE`` of the held records landed: ``observed_ratio`` reads over all of them (its documented branch,
    pinned in test_memory_ratio), so two landed records at 2.0 among eight that hold nothing read 1.2, not 2.0."""
    ws = 0.02
    assert w.landed_ratio_signal(2 * ws * 2.0, 10, 8, ws, 0.0) == pytest.approx(1.2)


def test_the_nightly_replay_runs_the_saved_seeds_of_its_own_world_only(tmp_path) -> None:
    import json

    world_a, world_b = (4.0, 1.5, 4.0, 0.0), (8.0, 1.0, 2.0, 0.9)
    saved = tmp_path / "tail-0.json"
    saved.write_text(json.dumps({"world": world_a, "seeds": [11, 12, 13]}))
    assert w.nightly_seeds(world_a, 1000, str(saved)) == [11, 12, 13]  # the saved seeds, not a fresh draw of 1000
    assert w.nightly_seeds(world_b, 1000, str(saved)) is None  # another world's file: that world is not replayed
    fresh = w.nightly_seeds(world_a, 5)
    assert len(fresh) == 5 and all(10**7 <= x < 10**9 for x in fresh)


def test_no_gate_takes_a_part_of_the_seeds_it_reports() -> None:
    """A control that runs on fewer seeds says so in ``SEED_SUBSET``; indexing or slicing ``seeds`` in a test would run seeds the
    report does not name."""
    import ast

    tree = ast.parse(Path(__file__).read_text())
    cut = [
        f"{fn.name}:{node.lineno}"
        for fn in tree.body
        if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test_")
        for node in ast.walk(fn)
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "seeds"
    ]
    # ``seeds[0]`` of a one-seed control is the whole list
    assert [c for c in cut if c.split(":")[0] not in {n for n, k in SEED_SUBSET.items() if k == 1}] == []
    assert [len(_seeds(name)) for name in SEED_SUBSET] == [min(k, len(replayable(CI_SEEDS))) for k in SEED_SUBSET.values()]
