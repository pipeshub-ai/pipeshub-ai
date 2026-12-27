"""Statistical gates for the record-concurrency controller (nightly, never per pull request).

The per-pull-request suite runs these worlds on fixed sets of seeds, so it cannot flake. This module runs them on fresh
random seeds and fails on a rate:

* every late-memory world (the heavy-tailed ones over ``RECORD_CONCURRENCY_TAIL_SEEDS``, default 1000, seeds; the others over
  ``RECORD_CONCURRENCY_LATE_SEEDS``, default 300): the adaptive pool runs out of memory in at most 0.8 x the runs the base does
  (plus a noise floor of two runs where the base has almost none), and, on the same seeds, the seeds where only the
  adaptive pool does stay below the seeds where only the base does (``paired_oom_violations``: no more than the base-only
  seeds and at most half of them plus one), which the noise floor cannot hide;
* the provider-limit worlds: the mean throughput is at least 0.92 of what the provider allows;
* the provider-incident worlds: recovery after the incident is at least 0.98 x the base's.

The share of seeds where only the adaptive pool runs out of memory, and the seconds both spend over the hard line, are
reported, not asserted: the share is the acceptance figure of the pending tail-aware estimator (1 % or less). They are
printed, recorded in the junit properties and written to the report file next to the seeds, so a junit skip or xfail
cannot turn the nightly red.

The seeds are written to ``$RECORD_CONCURRENCY_TAIL_OUT`` with the world's index added (default: the test's temp dir)
before any run, so a failure can be replayed. Locally::

    cd backend/python
    RECORD_CONCURRENCY_TAIL_SEEDS=200 python -m pytest tests/perf/indexing_throughput/test_record_concurrency_tail.py -p no:cacheprovider

To replay a failed night, download its seeds file (``record-concurrency-tail-<world index>.json`` in the nightly results)
and run that world on the saved seeds under the same assertions (the other worlds are skipped)::

    RECORD_CONCURRENCY_TAIL_REPLAY=record-concurrency-tail-0.json python -m pytest tests/perf/indexing_throughput/test_record_concurrency_tail.py -k world0 -p no:cacheprovider
"""

from __future__ import annotations

import json
import os
import random
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pytest

pytestmark = [pytest.mark.slow, pytest.mark.timeout(14400)]

SEEDS = int(os.environ.get("RECORD_CONCURRENCY_TAIL_SEEDS", "1000"))
LATE_SEEDS = int(os.environ.get("RECORD_CONCURRENCY_LATE_SEEDS", "300"))
WORKERS = int(os.environ.get("RECORD_CONCURRENCY_TAIL_WORKERS", "2"))
# (limit GiB, idle GiB, memory per declared memory, sigma of the record size)
TAIL_WORLDS = [(4.0, 1.5, 4.0, 1.4), (2.0, 0.9, 1.6, 1.4)]
LATE_WORLDS = [
    (lim, idle, k, 0.6)
    for lim, idle in ((2.0, 0.9), (4.0, 1.5))
    for k in (1.6, 4.0, 8.0)
]
WORLDS = [(w, SEEDS) for w in TAIL_WORLDS] + [(w, LATE_SEEDS) for w in LATE_WORLDS]
MAX_RUNS_VS_BASE = 0.8
NOISE_FLOOR_RUNS = 2  # in a world where the base has almost no runs out of memory, two of ours are noise
MAX_ADAPTIVE_ONLY_SHARE = (
    0.01  # the pending estimator's acceptance figure (reported, not asserted)
)
PROVIDER_FLOOR_NIGHTLY = 0.92  # the mean share of the provider limit over fresh seeds (per pull request: 0.90 on recorded seeds)
PROVIDER_SEEDS = int(os.environ.get("RECORD_CONCURRENCY_PROVIDER_SEEDS", "200"))


def one_seed(
    args: tuple[tuple[float, float, float, float], int],
) -> tuple[bool, bool, float, float]:
    """(the adaptive pool ran out of memory, the base did, seconds the adaptive pool spent over the hard line, the base's)."""
    from tests.unit.services.resource_governor.qa import record_concurrency_world as w
    from tests.unit.services.resource_governor.qa.test_record_concurrency_sim import (
        late_world,
    )

    (lim, idle, k, sigma), seed = args
    mine = w.run(late_world(lim, idle, k, sigma, "adaptive"), seed, w.PoolAdapter)[
        "procs"
    ][0]
    base = w.run(late_world(lim, idle, k, sigma, "today"), seed, w.PoolAdapter)[
        "procs"
    ][0]
    return mine["oom"] > 0, base["oom"] > 0, mine["over_hard_s"], base["over_hard_s"]


@pytest.fixture(
    scope="module",
    params=WORLDS,
    ids=lambda entry: f"world{WORLDS.index(entry)}",
)
def late_result(request, tmp_path_factory) -> tuple:
    """One run per world over fresh seeds: (world, adaptive OOM runs, base OOM runs, adaptive-only seeds, seeds file)."""
    world, count = request.param
    from tests.unit.services.resource_governor.qa import record_concurrency_world as w

    seeds = w.nightly_seeds(world, count, os.environ.get("RECORD_CONCURRENCY_TAIL_REPLAY"))
    if seeds is None:
        pytest.skip("RECORD_CONCURRENCY_TAIL_REPLAY holds the seeds of another world")
    count = len(seeds)
    default = tmp_path_factory.mktemp("tail") / "tail.json"
    base_out = Path(os.environ.get("RECORD_CONCURRENCY_TAIL_OUT", str(default)))
    out = base_out.with_name(
        f"{base_out.stem}-{WORLDS.index(request.param)}{base_out.suffix}"
    )
    out.write_text(json.dumps({"world": world, "seeds": seeds}))
    with ProcessPoolExecutor(max_workers=WORKERS) as pool:
        rows = list(pool.map(one_seed, [(world, s) for s in seeds], chunksize=8))
    mine, base = sum(r[0] for r in rows), sum(r[1] for r in rows)
    seconds, base_seconds = sum(r[2] for r in rows), sum(r[3] for r in rows)
    only = [s for s, r in zip(seeds, rows, strict=True) if r[0] and not r[1]]
    base_only = [s for s, r in zip(seeds, rows, strict=True) if r[1] and not r[0]]
    print(
        f"late-memory world {world}: adaptive out of memory {mine}, base {base}, adaptive-only {len(only)} of {count} "
        f"({len(only) / count:.1%}), base-only {len(base_only)}: {only}; seconds over the hard line {seconds:.0f} against the base's {base_seconds:.0f}"
    )
    out.with_suffix(".report.json").write_text(
        json.dumps({"world": world, "seeds": count, "adaptive_oom_runs": mine, "base_oom_runs": base,
                    "adaptive_only_seeds": only, "adaptive_only_share": len(only) / count, "base_only_seeds": len(base_only),
                    "seconds_over_hard": seconds, "base_seconds_over_hard": base_seconds})
    )  # fmt: skip
    return (
        world,
        mine,
        base,
        only,
        out,
        seconds,
        base_seconds,
        count,
        [(r[0], r[1]) for r in rows],
    )


def test_late_memory_worlds_run_out_of_memory_less_often_than_the_base(
    late_result, record_property
) -> None:
    """The hard arm. Reported, not asserted: the adaptive-only share and the seconds over the hard line."""
    _world, mine, base, only, out, seconds, base_seconds, count, pairs = late_result
    record_property("adaptive_oom_runs", mine)
    record_property("base_oom_runs", base)
    record_property("adaptive_only_share", len(only) / count)
    record_property("seconds_over_hard", round(seconds))
    record_property("base_seconds_over_hard", round(base_seconds))
    assert mine <= MAX_RUNS_VS_BASE * base + NOISE_FLOOR_RUNS, (
        f"{mine} runs out of memory against base {base} (seeds in {out})"
    )
    # The paired arm: on the same seeds, the seeds where only the adaptive pool runs out of memory against the seeds where
    # only the base does. The totals above can hide a regression behind their noise floor; this cannot.
    from tests.unit.services.resource_governor.qa.test_record_concurrency_sim import (
        paired_oom_violations,
    )

    assert paired_oom_violations(pairs) == [], (
        f"{paired_oom_violations(pairs)} (seeds in {out})"
    )


@pytest.mark.parametrize(
    ("hidden_tpm", "configured_tpm"),
    [(1e6, None), (8e5, None), (6e5, None), (4e5, None), (4e5, 1e6), (2.5e5, 1e6)],
)
def test_the_pool_reaches_the_providers_limit_over_fresh_seeds(
    hidden_tpm, configured_tpm
) -> None:
    """Statistical twin of the per-pull-request floor: the mean over fresh seeds is at least 0.92 of the provider's limit."""
    from tests.unit.services.resource_governor.qa import record_concurrency_world as w
    from tests.unit.services.resource_governor.qa.test_record_concurrency_sim import (
        provider_share,
    )

    rng = random.SystemRandom()
    seeds = [rng.randrange(10**7, 10**9) for _ in range(PROVIDER_SEEDS)]
    print(f"provider world {hidden_tpm:g}/{configured_tpm}: seeds {seeds}")
    share = provider_share(w.PoolAdapter, seeds, hidden_tpm, configured_tpm)
    assert share >= PROVIDER_FLOOR_NIGHTLY, (
        f"{share:.1%} of the provider limit {hidden_tpm:g}, seeds {seeds}"
    )


INCIDENT_FRESH_SEEDS = int(os.environ.get("RECORD_CONCURRENCY_INCIDENT_SEEDS", "12"))


def _recovery(args: tuple[str, tuple, int]) -> float:
    from tests.unit.services.resource_governor.qa import record_concurrency_world as w
    from tests.unit.services.resource_governor.qa.test_record_concurrency_sim import (
        incident_recovery,
    )

    controller, case, seed = args
    return incident_recovery(w.PoolAdapter, controller, case, [seed])


def test_recovery_after_a_provider_incident_over_fresh_seeds() -> None:
    """Statistical twin of the per-pull-request incident gate: every incident shape, fresh seeds, >= 0.98 x the base."""
    from tests.unit.services.resource_governor.qa.test_record_concurrency_sim import (
        INCIDENT_CASES,
    )

    rng = random.SystemRandom()
    seeds = [rng.randrange(10**7, 10**9) for _ in range(INCIDENT_FRESH_SEEDS)]
    print(f"incident worlds: seeds {seeds}")
    failures = []
    with ProcessPoolExecutor(max_workers=WORKERS) as pool:
        for case in INCIDENT_CASES:
            mine = sum(
                pool.map(_recovery, [("adaptive", case, s) for s in seeds])
            ) / len(seeds)
            base = sum(pool.map(_recovery, [("today", case, s) for s in seeds])) / len(
                seeds
            )
            if mine < 0.98 * base:
                failures.append(f"{case}: {mine:.2f} against base {base:.2f}")
    assert not failures, f"{failures}, seeds {seeds}"


def test_the_nightly_run_keeps_the_seeds_it_draws_in_the_uploaded_results() -> None:
    import yaml

    root = Path(__file__).resolve().parents[5]
    workflow = yaml.safe_load((root / ".github" / "workflows" / "perf-embedding.yml").read_text())
    steps = [st for job in workflow["jobs"].values() for st in job["steps"] if st.get("name") == "Embedding throughput cases"]
    assert len(steps) == 1
    assert steps[0]["env"]["RECORD_CONCURRENCY_TAIL_OUT"].startswith("${{ runner.temp }}/embed-perf/")
