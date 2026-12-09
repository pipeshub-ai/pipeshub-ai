"""Self-tests of the W1 store-level A/B rules (``tests/perf/indexing_throughput/w1_ab.py``): decision, pair validity, disk guard.

Each test names the mistake it catches. ``test_old_rule_control_does_not_pass`` and the mutation notes show the weaker
sequential rule (it passes about 14% of the time when there is no saving) failing here.
"""

from __future__ import annotations

import math
import random
import statistics

import pytest

from tests.perf.indexing_throughput import w1_ab


def _old_rule(deltas: list[float]) -> str:
    """The earlier rule: pass at 3 if mean - 2 SE > 0, extend to 6, fail only when mean + 2 SE < 0."""
    for n in range(3, len(deltas) + 1):
        d = deltas[:n]
        mean, se = statistics.fmean(d), statistics.stdev(d) / math.sqrt(n)
        if mean - 2 * se > 0:
            return "pass"
        if mean + 2 * se < 0:
            return "fail"
    return "undecided"


def test_decision_rule_cases() -> None:
    # fewer than 3 pairs: never decides
    assert w1_ab.decide([0.5, 0.5]).outcome == "continue"
    # a clear saving of 0.2 with small noise does not pass before 6 pairs
    clear = [0.20, 0.21, 0.19, 0.20, 0.22, 0.18]
    for n in (3, 4, 5):
        assert w1_ab.decide(clear[:n]).outcome == "continue"
    assert w1_ab.decide(clear).outcome == "pass"
    # no saving: futility fires at 3 pairs
    zero = [0.001, -0.002, 0.0005, 0.0, 0.001, -0.001]
    d = w1_ab.decide(zero[:3])
    assert (d.outcome, d.reason) == ("fail", "futility")
    # a saving that is real but below materiality: futility FAIL, not a pass
    small = [0.020, 0.022, 0.018, 0.021, 0.019, 0.020]
    assert w1_ab.decide(small[:3]).outcome == "fail"
    seq = w1_ab.run_sequence(
        small
    )  # the driver feeds pairs one at a time: stopped at 3, never reaches a pass
    assert (seq.outcome, seq.reason, seq.pairs) == ("fail", "futility", 3)
    assert (
        w1_ab.run_sequence(clear).outcome == "pass"
        and w1_ab.run_sequence(clear).pairs == 6
    )
    # noisy: undecided until 6, then FAIL because mean - 2 SE <= 0
    noisy = [0.30, -0.10, 0.25, -0.05, 0.28, -0.08]
    assert w1_ab.decide(noisy[:3]).outcome == "continue"
    d6 = w1_ab.decide(noisy)
    assert (d6.outcome, d6.reason) == ("fail", "mean_minus_2se_not_positive")
    with pytest.raises(ValueError):
        w1_ab.decide([0.1] * 7)


def test_futility_thresholds() -> None:
    # at 3 pairs the one-sided t is 2.92: mean + 2.92 SE just under / just over the 0.05 materiality
    base = [0.0, 0.1, 0.2]  # sd 0.1, SE 0.0577
    mean, se = statistics.fmean(base), statistics.stdev(base) / math.sqrt(3)
    assert (
        mean + 2.92 * se > w1_ab.MATERIALITY
        and w1_ab.decide(base).outcome == "continue"
    )
    shifted = [
        x - 0.2 for x in base
    ]  # mean -0.1: mean + 2.92 SE = 0.069 > 0.05 -> still continue; shift more
    assert w1_ab.decide([x - 0.3 for x in base]).outcome == "fail"
    assert w1_ab.decide(shifted).outcome in ("continue", "fail")
    assert w1_ab.FUTILITY_T == {3: 2.92, 4: 2.35, 5: 2.13}


def test_old_rule_control_does_not_pass() -> None:
    """A result that passes at 3 pairs under the old rule must not pass here (it also does not decide before 6)."""
    result = [0.12, 0.10, 0.14, 0.01, -0.09, 0.02]
    assert _old_rule(result) == "pass"  # the weaker rule passes it at 3 pairs
    assert (
        w1_ab.decide(result[:3]).outcome == "continue"
    )  # this rule decides nothing at 3
    assert (
        w1_ab.decide(result).outcome == "fail"
    )  # and the full 6 pairs do not clear 2 SE


def test_null_false_pass_rate() -> None:
    """No true saving: the pass rate stays near 5% (5.2% at a fixed 6 pairs), far below the old rule's ~14%."""
    rng = random.Random(20261208)
    runs, new_pass, old_pass = 4000, 0, 0
    for _ in range(runs):
        deltas = [rng.gauss(0.0, 0.1) for _ in range(w1_ab.PAIRS)]
        new_pass += w1_ab.decide(deltas).outcome == "pass"
        old_pass += _old_rule(deltas) == "pass"
    assert new_pass / runs <= 0.07
    assert (
        old_pass / runs >= 0.10
    )  # the control: the weaker rule is visibly worse on the same draws


def test_futility_never_fails_a_real_large_saving_often() -> None:
    """A true saving of 0.25 with sd 0.1 reaches a pass most of the time and is rarely stopped for futility."""
    rng = random.Random(7)
    outcomes = [
        w1_ab.decide([rng.gauss(0.25, 0.1) for _ in range(6)]).outcome
        for _ in range(500)
    ]
    assert outcomes.count("pass") / 500 >= 0.95


def test_pair_valid_only_by_load() -> None:
    assert w1_ab.pair_valid([4.0, 8.9, 9.0, 3.0])
    assert not w1_ab.pair_valid([4.0, 9.1, 3.0, 3.0])
    assert not w1_ab.pair_valid([])
    assert w1_ab.LOAD_LIMIT == 9.0


def test_pair_is_not_filtered_by_outcome() -> None:
    """The validity function has no outcome input: a pair whose arms differ by 40% is as valid as any other."""
    import inspect

    assert list(inspect.signature(w1_ab.pair_valid).parameters) == [
        "load_1min",
        "limit",
    ]
    # the same loads give the same answer whatever the arms' CPU was
    assert w1_ab.pair_valid([5.0, 5.0, 5.0, 5.0]) is True


def test_retry_limit() -> None:
    assert w1_ab.pair_action(True, 0) == "accept"
    assert w1_ab.pair_action(False, 0) == "retry"
    assert w1_ab.pair_action(False, 1) == "retry"
    assert w1_ab.pair_action(False, 2) == "not_decided"


def test_disk_budget_is_the_sum_of_cells() -> None:
    assert w1_ab.disk_budget_gb(12, 4) == pytest.approx(
        25 + 16 * 0.9
    )  # 39.4 GB, not 25 + one cell
    assert w1_ab.disk_budget_gb(12, 4) > w1_ab.disk_budget_gb(1, 0) + 10


def test_disk_stop_stops_the_series() -> None:
    free = iter([40.0, 31.0, 24.9, 60.0, 60.0])
    guard = w1_ab.DiskGuard(lambda: next(free))
    assert guard.check() and guard.check()
    assert guard.check() is False and guard.stopped
    assert guard.last_free_gb == 24.9
    # space coming back does not restart the series
    assert guard.check() is False
    assert guard.check() is False
    # exactly the floor is allowed, just under is not
    assert w1_ab.DiskGuard(lambda: 25.0).check() is True
    assert w1_ab.DiskGuard(lambda: 24.99).check() is False


def test_significant_but_immaterial_saving_fails_at_six() -> None:
    """mean - 2 SE > 0 is not enough: a saving under the materiality threshold fails even when it is statistically clear."""
    tiny = [0.030, 0.031, 0.029, 0.030, 0.032, 0.028]
    d = w1_ab.decide(tiny)                       # fed whole, i.e. as if futility had not fired earlier
    assert (d.outcome, d.reason) == ("fail", "significant_but_below_materiality")
    ok = [0.060, 0.061, 0.059, 0.060, 0.062, 0.058]
    assert w1_ab.decide(ok).outcome == "pass"
