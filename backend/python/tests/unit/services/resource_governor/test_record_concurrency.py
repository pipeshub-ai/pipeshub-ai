"""The per-pool record-concurrency controller: pure signals in, a limit and a reason out."""

from __future__ import annotations

import math
import random
from dataclasses import replace

import pytest

from app.services.resource_governor.record_concurrency import (
    REASONS,
    ControllerConfig,
    Decision,
    KeySignals,
    PoolConfig,
    PoolController,
    PoolSignals,
    RecordConcurrencyController,
    cap_growth,
    key_verdict,
    little_target,
    memory_step_limit,
    policy_hold_reason,
)

SHORT = KeySignals(
    share=0.3, admissions=100, zero_wait_admissions=100
)  # tokens are free: the work is short
BOUND = KeySignals(share=0.6, admissions=100, zero_wait_admissions=2, waiting_batches=9)
AT_TARGET = KeySignals(share=0.99, admissions=100, zero_wait_admissions=100)
ROOMY = {
    "room": 50,
    "dynamic_headroom": 4.0,
    "declared_per_record": 0.02,
    "k_hat": 1.0,
    "k_obs": 1.0,
}


def sig(c: PoolController, now: float, **kw: object) -> PoolSignals:
    base = {
        "now": now,
        "in_use": c.limit,
        "keys": (SHORT,),
        "mem_raw": 0.4,
        "utilisation": 1.0,
        "warm_unlanded": 0,
        **ROOMY,
    }
    base.update(kw)
    return PoolSignals(**base)  # type: ignore[arg-type]


def make(
    initial: int = 8,
    floor: int = 2,
    ceiling: int = 64,
    *,
    landed: bool = True,
    **kw: object,
) -> PoolController:
    """A controller; by default its warm-start records (at least ten) have landed, five seconds each."""
    c = PoolController(PoolConfig(initial, floor, ceiling), **kw)  # type: ignore[arg-type]
    if landed:
        c.step(sig(c, -100.0, new_leads=(5.0,) * max(10, initial), keys=(AT_TARGET,)))
    return c


def drive(
    c: PoolController,
    ticks: int,
    *,
    start: float = 0.0,
    step: float = 5.0,
    **kw: object,
) -> list[Decision]:
    return [c.step(sig(c, start + step * i, **kw)) for i in range(ticks)]


def test_grows_little_bounded_then_by_one() -> None:
    c = make()
    d = c.step(sig(c, 100))
    assert (d.limit, d.reason) == (
        16,
        "grow",
    )  # doubled: share 0.3 asks for far more, bounded by twice the pool
    c.step(sig(c, 110, keys=(BOUND,)))  # the bucket binds for the first time
    assert c.reason == "rate_bound"
    d = c.step(
        sig(
            c,
            120,
            keys=(KeySignals(share=0.9, admissions=100, zero_wait_admissions=100),),
        )
    )
    assert (d.limit, d.reason) == (
        17,
        "grow",
    )  # one record at a time after the first bind


def test_little_estimate_sizes_the_first_step() -> None:
    c = make(ceiling=1000)
    share = 0.8
    d = c.step(
        sig(
            c,
            100,
            keys=(KeySignals(share=share, admissions=50, zero_wait_admissions=50),),
        )
    )
    assert d.limit == max(9, min(16, math.ceil(1.1 * 8 * 0.97 / share)))


def test_bucket_queue_holds_and_never_releases() -> None:
    c = make(initial=20)
    for d in drive(c, 50, start=100, step=10, keys=(BOUND,)):
        assert (d.limit, d.reason) == (20, "rate_bound")


@pytest.mark.parametrize(
    ("zero_share", "bound"), [(0.0, True), (0.09, True), (0.11, False), (0.5, False)]
)
def test_bound_is_the_share_of_zero_wait_admissions(
    zero_share: float, bound: bool
) -> None:
    c = make()
    k = KeySignals(
        share=0.3, admissions=100, zero_wait_admissions=round(100 * zero_share)
    )
    assert (c.step(sig(c, 100, keys=(k,))).reason == "rate_bound") is bound


def test_a_burst_of_one_records_own_batches_is_not_a_bound_key() -> None:
    c = make()
    k = KeySignals(
        share=0.3, admissions=100, zero_wait_admissions=70, waiting_batches=30
    )
    assert c.step(sig(c, 100, keys=(k,))).reason == "grow"


def test_no_admissions_with_batches_waiting_is_bound() -> None:
    c = make()
    k = KeySignals(share=0.3, admissions=0, waiting_batches=4)
    assert c.step(sig(c, 100, keys=(k,))).reason == "rate_bound"


def test_at_target_and_window_hold() -> None:
    c = make()
    assert c.step(sig(c, 100, keys=(AT_TARGET,))).reason == "at_target"
    assert c.step(sig(c, 110, keys=(replace(SHORT, capped=True),))).reason == "window"


def test_a_key_with_no_traffic_does_not_double_the_pool() -> None:
    c = make()
    idle = KeySignals(share=0.0, admissions=0, waiting_batches=0)
    d = c.step(sig(c, 100, keys=(idle,)))
    assert (d.limit, d.reason, d.defer) == (8, "supply", False)


def test_hard_and_soft_cuts_once_per_holdoff() -> None:
    c = make(initial=16)
    assert c.step(sig(c, 0, mem_raw=0.85)).limit == 8
    assert [d.limit for d in drive(c, 4, start=5, mem_raw=0.85)] == [
        8,
        8,
        8,
        8,
    ]  # held for four ticks
    assert c.step(sig(c, 30, mem_raw=0.85)).limit == 4  # then one more cut
    c = make(initial=16)
    assert c.step(sig(c, 0, mem_raw=0.72)).limit == 12
    assert [d.limit for d in drive(c, 2, start=5, mem_raw=0.72)] == [12, 12]
    assert c.step(sig(c, 15, mem_raw=0.72)).limit == 9


@pytest.mark.parametrize(
    "kw", [{"vector_store_unavailable": True}, {"memory_incident": True}]
)
def test_hard_pressure_without_a_memory_reading(kw: dict[str, bool]) -> None:
    c = make(initial=16)
    assert c.step(sig(c, 0, mem_raw=None, **kw)).limit == 8


def test_decreases_never_go_below_the_floor_or_above_the_ceiling() -> None:
    c = make(initial=3, floor=3, ceiling=3)
    assert {d.limit for d in drive(c, 10, mem_raw=0.9)} == {3}
    one = make(initial=1, floor=2, ceiling=1)  # an operator ceiling of one record
    assert {d.limit for d in drive(one, 10, mem_raw=0.9)} == {1}
    assert {d.limit for d in drive(one, 10, start=100, mem_raw=0.4)} == {1}


def test_construction_clamps_the_limit() -> None:
    assert PoolController(PoolConfig(initial=50, floor=2, ceiling=3)).limit == 3
    assert PoolController(PoolConfig(initial=1, floor=4, ceiling=9)).limit == 4


@pytest.mark.parametrize(
    ("initial", "floor", "ceiling"), [(1, 1, 1), (2, 2, 3), (3, 2, 3)]
)
def test_the_limit_stays_within_floor_and_ceiling_under_random_inputs(
    initial: int, floor: int, ceiling: int
) -> None:
    rng = random.Random(initial * 31 + ceiling)
    c = make(initial, floor, ceiling)
    for i in range(1500):
        c.step(
            sig(
                c,
                5.0 * i,
                mem_raw=rng.choice([0.3, 0.75, 0.9, None]),
                room=rng.choice([None, -5, 0, 9]),
                throttles=rng.choice([0, 0, 1]),
                keys=rng.choice([(), (SHORT,), (BOUND,)]),
                in_use=rng.randrange(0, 5),
            )
        )
        assert min(floor, ceiling) <= c.limit <= ceiling


def test_growth_never_passes_the_ceiling() -> None:
    c = make(initial=8, ceiling=10)
    for d in drive(c, 20, start=100, step=100):
        assert d.limit <= 10
    assert c.limit == 10 and c.reason == "ceiling"


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"write_ratio": 2.5}, "write_pressure"),
        ({"write_errors": 1}, "write_pressure"),
        ({"graph_wait_over": True}, "graph_wait"),
        ({"mem_raw": 0.71}, "mem_soft"),
    ],
)
def test_soft_pressure_signals_cut_by_a_quarter(
    kw: dict[str, object], reason: str
) -> None:
    c = make(initial=16)
    d = c.step(sig(c, 0, **kw))
    assert (d.limit, d.reason) == (12, reason)


def test_write_ratio_of_two_is_not_pressure() -> None:
    c = make()
    assert c.step(sig(c, 0, write_ratio=2.0)).reason == "grow"


def test_one_shortfall_is_taken_off_once_while_the_pool_drains() -> None:
    """The records in flight finish minutes after a cut, and until then the room reads the same: the limit is what they are plus the room."""
    c = make(initial=14)
    limits = [c.step(sig(c, 5.0 * i, in_use=14, room=-2)).limit for i in range(12)]
    assert limits == [12] * 12
    assert c.step(sig(c, 60, in_use=14, room=-2)).reason == "draining"
    assert c.step(sig(c, 65, in_use=13, room=-1)).limit == 12
    # A shortfall that grows meanwhile is taken off, a quarter of the limit a tick at most, down to what fits and to the floor.
    assert [c.step(sig(c, 70 + 5 * i, in_use=13, room=-7)).limit for i in range(4)] == [9, 6, 6, 6]
    assert [c.step(sig(c, 90 + 5 * i, in_use=13, room=-30)).limit for i in range(5)] == [4, 3, 2, 2, 2]


def test_ledger_is_the_only_release() -> None:
    c = make(initial=20)
    assert c.step(sig(c, 0, room=-3)).limit == 17  # the pool plus the room
    assert c.step(sig(c, 5, room=-30)).limit == 12  # at most a quarter: 0.75 * 17
    c2 = make(initial=20)
    assert c2.step(sig(c2, 0, room=0)).reason == "ledger" and c2.limit == 20
    c3 = make(initial=20)
    assert c3.step(sig(c3, 0, room=2)).limit == 22  # growth is bounded by the room


# ----- the growth threshold ------------------------------------------------------------------
def test_a_throttle_cuts_a_quarter_once_per_holdoff_and_sets_the_threshold() -> None:
    # the controller owns the reaction to a provider throttle (the policy does not halve an adaptive index pool)
    c = make(initial=16)
    d = c.step(sig(c, 100, throttles=3))
    assert (d.limit, d.reason) == (12, "rate_throttled")
    assert c.growth_threshold == 12
    assert [c.step(sig(c, 105 + 5 * i, throttles=3)).limit for i in range(2)] == [
        12,
        12,
    ]  # the hold-off
    assert (
        c.step(sig(c, 115, throttles=3)).limit == 9
    )  # a throttle that persists cuts again
    assert c.growth_threshold == 9


def test_regrowth_after_a_throttle_is_one_record_at_a_time() -> None:
    c = make(initial=16)
    c.step(sig(c, 100, throttles=1))
    drive(c, 2, start=105)  # hold-off
    sizes = [d.limit for d in drive(c, 10, start=115) if d.reason == "grow"]
    # one record at a time inside the threshold's window, then a probe back to the level the provider carried
    assert sizes[:4] == [13, 14, 15, 16]


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"mem_raw": 0.72}, "mem_soft"),
        ({"mem_raw": 0.85}, "mem_hard"),
        ({"write_errors": 1}, "write_pressure"),
    ],
)
def test_any_cut_sets_a_threshold_that_regrowth_passes_additively(
    kw: dict[str, object], reason: str
) -> None:
    c = make(initial=16)
    c.step(sig(c, 0, **kw))
    cut = c.limit
    assert c.reason == reason and c.growth_threshold == cut
    grown = [d.limit for d in drive(c, 12, start=100, step=30) if d.reason == "grow"]
    assert grown == [cut + i for i in range(1, len(grown) + 1)] and len(grown) >= 6


def test_policy_shrink_through_the_public_interface() -> None:
    c = make(initial=16)
    c.on_policy_shrink(100, 16, 10)
    assert c.limit == 10 and c.growth_threshold == 10
    ticks = drive(c, 3, start=105)
    assert [d.reason for d in ticks] == ["holdoff", "holdoff", "grow"]
    assert (
        ticks[0].limit == ticks[1].limit == 10 and ticks[2].limit == 11
    )  # one record: above the threshold


def test_policy_shrink_never_goes_below_the_floor_and_never_raises() -> None:
    c = make(initial=16, floor=6)
    c.on_policy_shrink(0, 16, 2)
    assert c.limit == 6
    c.on_policy_shrink(1, 6, 40)
    assert c.limit == 6


def test_the_cap_function_contract() -> None:
    assert cap_growth(None, 8, 32) == 32
    assert cap_growth(12, 8, 32) == 12  # up to the threshold
    assert cap_growth(12, 12, 32) == 13  # past it: one record
    assert cap_growth(12, 20, 32) == 21
    assert cap_growth(12, 10, 10) == 10  # not growth: untouched
    assert cap_growth(3, 5, 4) == 4


def test_pressure_between_ticks_is_cut_at_the_next_tick() -> None:
    c = make(initial=16)
    c.step(sig(c, 0, keys=(AT_TARGET,)))
    assert (c.step(sig(c, 5, mem_raw=0.95)).limit, c.reason) == (8, "mem_hard")


# ----- missing signals: the policy raises, the controller defers ---------------------------
@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"keys": ()}, "missing"),
        ({"keys": (KeySignals(limited=False),)}, "missing"),
        (
            {"keys": (KeySignals(share=None, admissions=10, zero_wait_admissions=10),)},
            "missing",
        ),
        ({"room": None}, "missing"),
        ({"graph_wait_over": None}, "missing"),
        ({"mem_raw": None}, "unknown"),
    ],
)
def test_a_missing_signal_defers_to_the_policy(
    kw: dict[str, object], reason: str
) -> None:
    c = make(initial=4, ceiling=40)
    for d in drive(c, 60, start=0, **kw):
        assert d == Decision(4, reason, defer=True)  # never raises, never decides


def test_a_deferred_pool_is_still_cut_under_pressure() -> None:
    c = make(initial=16)
    d = c.step(sig(c, 0, keys=(), mem_raw=0.9))
    assert (d.limit, d.defer) == (8, False)
    d = c.step(sig(c, 5, keys=(), room=-4))
    assert d.reason == "ledger" and not d.defer and d.limit < 8


def test_a_deferred_pool_is_not_held_by_the_growth_holds() -> None:
    c = make()
    d = c.step(sig(c, 0, keys=(), lease_wait=5.0, in_use=20, cooling=True))
    assert d.defer and d.reason == "missing"


def test_a_key_with_no_limit_among_limited_ones_follows_the_majority() -> None:
    c = make(initial=4, ceiling=40)
    keys = (KeySignals(limited=False, weight=0.7), replace(SHORT, weight=0.3))
    assert c.step(sig(c, 0, keys=keys)).defer
    keys = (KeySignals(limited=False, weight=0.3), replace(SHORT, weight=0.7))
    assert not c.step(sig(c, 10, keys=keys)).defer


def test_a_policy_cooldown_and_grow_hold_hold_the_pool() -> None:
    c = make()
    assert c.step(sig(c, 0, cooling=True)).reason == "cooldown"
    assert c.step(sig(c, 5, grow_hold="latency")).reason == "grow_hold"
    assert c.limit == 8


# ----- landing -------------------------------------------------------------------------------
def test_no_growth_until_every_warm_start_record_has_landed() -> None:
    c = make(landed=False)
    d = c.step(sig(c, 5, warm_unlanded=8))
    assert (d.limit, d.reason) == (8, "landing")  # from the very first tick
    # four warm-start records and four refills of them landed: the refills must not stand in for the slow four
    d = c.step(sig(c, 10, new_leads=(3.0,) * 8, warm_unlanded=4))
    assert (d.limit, d.reason) == (8, "landing")
    d = c.step(sig(c, 15, new_leads=(3.0,) * 4, warm_unlanded=0))
    assert (d.limit, d.reason) == (16, "grow")


def test_a_small_pool_needs_only_its_own_records_to_land() -> None:
    c = make(initial=2, landed=False)
    assert c.step(sig(c, 5, new_leads=(1.0, 1.0))).reason == "grow"


def test_the_lead_estimate_gates_the_next_raise() -> None:
    # the eight warm-start records landed after two seconds each: the next raise waits max(period, 2 s) = 5 s
    c = make(landed=False)
    assert c.step(sig(c, 0, new_leads=(2.0,) * 8)).reason == "grow"
    assert c.step(sig(c, 4, in_use=c.limit)).reason == "landing"
    assert c.step(sig(c, 5.5, in_use=c.limit)).reason == "grow"
    # fewer than five landed: the thirty second prior applies to the lead as well
    c = make(initial=2, landed=False)
    assert c.step(sig(c, 0, new_leads=(2.0, 2.0))).reason == "grow"
    assert c.step(sig(c, 20, in_use=c.limit)).reason == "landing"


def test_a_raise_waits_for_the_last_one_to_land() -> None:
    c = make()
    assert (
        c.step(sig(c, 100, new_leads=(20.0,) * 20)).reason == "grow"
    )  # the p90 lead is now twenty seconds
    assert c.step(sig(c, 110, in_use=c.limit)).reason == "landing"
    assert c.step(sig(c, 119, in_use=c.limit)).reason == "landing"
    d = c.step(sig(c, 121, in_use=c.limit))
    assert (d.limit, d.reason) == (32, "grow")


def test_a_raise_the_policy_refused_is_undone() -> None:
    c = make()
    c.step(sig(c, 100))
    assert c.limit == 16 and c.reason == "grow"
    c.commit(8)  # the policy's memory target is the limit it already had
    assert (c.limit, c.reason) == (8, "memory_target")
    assert c.step(sig(c, 101, in_use=8)).reason == "grow"  # not held by landing


def test_a_partly_applied_raise_still_waits_for_landing() -> None:
    c = make()
    c.step(sig(c, 100))
    assert c.limit == 16
    c.commit(10)  # the policy let two of the eight new records through
    assert (c.limit, c.reason) == (10, "grow")
    assert (
        c.step(sig(c, 101, in_use=10)).reason == "landing"
    )  # those two have to land first


def test_commit_follows_a_lower_written_limit_and_ignores_a_higher_one() -> None:
    c = make(initial=12)
    c.commit(9)
    assert c.limit == 9
    c.commit(30)
    assert c.limit == 9


def test_the_controller_follows_the_registry_limit() -> None:
    c = make(initial=8)
    c.step(sig(c, 0, registry_limit=14, in_use=14, keys=(AT_TARGET,)))
    assert c.limit == 14  # the policy raised the pool between ticks
    c.step(sig(c, 5, registry_limit=1, in_use=2, keys=(AT_TARGET,)))
    assert c.limit == 2  # clamped to the floor


# ----- in-use holds --------------------------------------------------------------------------
def test_hold_on_in_use_not_equal_to_the_limit() -> None:
    c = make()
    assert c.step(sig(c, 0, in_use=12)).reason == "draining"
    d = c.step(sig(c, 5, in_use=5, utilisation=0.5))
    assert (d.limit, d.reason) == (8, "supply")
    assert (
        c.step(sig(c, 10, in_use=7, utilisation=0.95)).reason == "grow"
    )  # a late refill
    c = make()
    assert (
        c.step(sig(c, 0, in_use=5, utilisation=0.5, blocked_acquires=2)).reason
        == "grow"
    )


def test_cluster_lease_wait_is_checked_before_the_pool_is_checked() -> None:
    c = make()
    assert (
        c.step(sig(c, 0, lease_wait=2.0, in_use=3, utilisation=0.3)).reason
        == "cluster_lease"
    )
    assert (
        c.step(sig(c, 5, lease_wait=2.0, in_use=20)).reason == "cluster_lease"
    )  # not "draining"


# ----- growth sized from observed memory -----------------------------------------------------
def test_growth_step_is_at_most_half_the_dynamic_headroom() -> None:
    k = KeySignals(share=0.05, admissions=9, zero_wait_admissions=9)
    c = make(ceiling=500)
    # a headroom of 2.0 at 0.02 per record and k = 4 allows 0.5 * 2.0 / (4 * 0.02) = 12 records; twice the pool is smaller
    assert (
        c.step(sig(c, 0, room=100, dynamic_headroom=2.0, k_obs=4.0, keys=(k,))).limit
        == 16
    )
    c = make(ceiling=500)
    assert c.step(
        sig(c, 0, room=100, dynamic_headroom=0.5, k_obs=4.0, keys=(k,))
    ).limit == 8 + math.floor(0.5 * 0.5 / (4.0 * 0.02))


def test_the_larger_of_learned_and_observed_ratio_sizes_the_step() -> None:
    k = KeySignals(share=0.05, admissions=9, zero_wait_admissions=9)
    results = {}
    for name, (k_hat, k_obs) in {
        "learned": (6.0, 1.0),
        "observed": (1.0, 6.0),
        "low": (1.0, 1.0),
    }.items():
        c = make(ceiling=500)
        results[name] = c.step(
            sig(
                c,
                0,
                room=100,
                dynamic_headroom=1.0,
                k_hat=k_hat,
                k_obs=k_obs,
                keys=(k,),
            )
        ).limit
    assert (
        results["learned"]
        == results["observed"]
        == 8 + math.floor(0.5 * 1.0 / (6.0 * 0.02))
    )
    assert results["low"] > results["observed"]


def test_no_growth_on_a_headroom_the_unlanded_records_already_owe() -> None:
    # four of eight records unlanded, almost no headroom, the prior ratio: the reserve alone stops growth
    k = KeySignals(share=0.05, admissions=9, zero_wait_admissions=9)
    for headroom in (0.0, 0.01):
        c = make(initial=8)
        d = c.step(
            sig(
                c,
                0,
                keys=(k,),
                k_obs=1.0,
                unlanded=4,
                dynamic_headroom=headroom,
                mem_raw=0.69,
            )
        )
        assert d.limit == 8 and not d.defer and d.reason == "ledger", (headroom, d)


def test_the_pool_follows_the_keys_that_carry_most_of_its_records() -> None:
    c = make()
    assert (
        c.step(
            sig(c, 0, keys=(replace(BOUND, weight=0.7), replace(SHORT, weight=0.3)))
        ).reason
        == "rate_bound"
    )
    assert (
        c.step(
            sig(c, 10, keys=(replace(BOUND, weight=0.3), replace(SHORT, weight=0.7)))
        ).reason
        == "grow"
    )
    c = make()
    assert c.step(
        sig(c, 0, keys=(replace(BOUND, weight=0.5), replace(SHORT, weight=0.5)))
    ).reason in {"rate_bound", "split_keys"}
    assert c.limit == 8


# ----- contracts of the small pure functions and the protocol -------------------------------
def test_controller_satisfies_the_protocol() -> None:
    assert isinstance(make(), RecordConcurrencyController)


def test_policy_hold_reason_contract() -> None:
    base = PoolSignals(now=0.0, in_use=1, k_obs=1.0, warm_unlanded=0)
    assert policy_hold_reason(base) is None
    assert policy_hold_reason(replace(base, cooling=True)) == "cooldown"
    assert policy_hold_reason(replace(base, grow_hold="latency")) == "grow_hold"
    assert (
        policy_hold_reason(replace(base, cooling=True, grow_hold="latency"))
        == "cooldown"
    )


def test_memory_step_limit_contract() -> None:
    base = PoolSignals(
        now=0.0,
        in_use=8,
        k_obs=2.0,
        warm_unlanded=0,
        dynamic_headroom=1.0,
        declared_per_record=0.02,
        k_hat=1.0,
    )
    assert memory_step_limit(base, 100) == 12  # 0.5 * 1.0 / (2 * 0.02)
    assert memory_step_limit(base, 5) == 5  # never above the ledger room
    assert (
        memory_step_limit(replace(base, outstanding_gb=-3.0), 100) == 12
    )  # a negative figure is a caller bug: no widening
    assert memory_step_limit(replace(base, declared_per_record=0.0), 100) == 0
    assert (
        memory_step_limit(replace(base, k_hat=5.0, k_obs=1.0), 100) == 5
    )  # the learned ratio wins when larger
    # memory that earlier records have yet to land (the ledger's figure) is reserved first
    assert (
        memory_step_limit(replace(base, outstanding_gb=0.16), 100) == 10
    )  # 0.16 of the 1.0
    assert (
        memory_step_limit(replace(base, outstanding_gb=1.6), 100) == 0
    )  # nothing left: no growth, never negative
    assert (
        memory_step_limit(replace(base, unlanded=40), 100) == 12
    )  # a count of records is not memory: the step reads the ledger's figure only


def test_the_step_reads_the_ledgers_figure_and_estimates_nothing_itself() -> None:
    base = PoolSignals(
        now=0.0, in_use=8, k_obs=2.0, warm_unlanded=0, dynamic_headroom=1.0, declared_per_record=0.02, k_hat=1.0, unlanded=4,
    )
    assert memory_step_limit(base, 100) == 12  # four unlanded records, no figure from the ledger: nothing is charged here
    assert memory_step_limit(replace(base, outstanding_gb=0.16), 100) == 10  # 0.16 of the 1.0 headroom leaves 0.84 -> 10 records


def test_key_verdict_contract() -> None:
    assert key_verdict(BOUND, 0.10) == "bound"
    assert (
        key_verdict(replace(BOUND, capped=True), 0.10) == "bound"
    )  # bound outranks the window
    assert key_verdict(replace(SHORT, capped=True), 0.10) == "window"
    assert key_verdict(AT_TARGET, 0.10) == "at_target"
    assert key_verdict(SHORT, 0.10) == "short"
    assert key_verdict(KeySignals(share=0.0), 0.10) == "idle"
    assert (
        key_verdict(KeySignals(admissions=100, zero_wait_admissions=15), 0.20)
        == "bound"
    )  # the threshold is a parameter


def test_little_target_contract() -> None:
    assert little_target(8, 1.2) == 9  # a small gap: at least one record
    assert little_target(8, 0.05) == 16  # never more than twice
    assert little_target(8, 0.0) == 16
    assert little_target(10, 0.8) == math.ceil(1.1 * 10 * 0.97 / 0.8)


def test_a_controller_with_another_sizer_can_be_injected() -> None:
    k = KeySignals(share=0.05, admissions=9, zero_wait_admissions=9)
    c = make(ceiling=500, memory_sizer=lambda _s, room: room)
    assert c.step(sig(c, 0, k_obs=1.0, keys=(k,))).limit == 16


def test_the_threshold_of_the_zero_wait_share_is_configurable() -> None:
    k = KeySignals(share=0.3, admissions=100, zero_wait_admissions=15)
    c = make(settings=ControllerConfig(zero_wait_threshold=0.20))
    assert c.step(sig(c, 0, keys=(k,))).reason == "rate_bound"
    c = make()
    assert c.step(sig(c, 0, keys=(k,))).reason == "grow"


def test_random_walk_keeps_the_invariants() -> None:
    rng = random.Random(7)
    c = make(initial=6, floor=3, ceiling=30)
    now = 0.0
    for _ in range(3000):
        now += rng.uniform(4.5, 5.5)
        pressure = rng.random() < 0.1
        before = c.limit
        s = sig(
            c,
            now,
            keys=rng.choice([(), (SHORT,), (BOUND,), (AT_TARGET,)]),
            in_use=rng.choice(
                [c.limit, c.limit, c.limit, max(0, c.limit - 2), c.limit + 1]
            ),
            mem_raw=rng.choice([0.4, 0.5, 0.75, 0.9])
            if pressure
            else rng.choice([0.4, 0.5, None]),
            room=rng.choice([None, -2, 0, 3, 40]),
            throttles=int(rng.random() < 0.05),
            lease_wait=rng.choice([0.0, 0.0, 3.0]),
            utilisation=rng.random(),
            cooling=rng.random() < 0.1,
            new_leads=tuple(rng.uniform(1, 30) for _ in range(rng.randrange(3))),
        )
        d = c.step(s)
        assert d.reason in REASONS
        assert 3 <= d.limit <= 30
        calm = (s.mem_raw is None or s.mem_raw < 0.7) and not s.throttles
        released = d.limit < before
        assert not released or not calm or (s.room is not None and s.room < 0), (
            before,
            d,
            s,
        )
        assert not (d.defer and d.limit > before), (
            before,
            d,
        )  # a deferred tick never raises


def test_growth_waits_when_unlanded_records_owe_the_whole_headroom() -> None:
    # seed 31021 (4 GiB, k 8) at t = 533: seven records in the pool, four unlanded, observed ratio 12.25,
    # headroom 0.565 GiB: the four owe 4 x 0.02 x 12.25 = 0.98 GiB (the ledger's figure), so the pool must not take another record
    k = KeySignals(share=0.05, admissions=9, zero_wait_admissions=9)
    c = make(initial=7, ceiling=16)
    d = c.step(
        sig(
            c,
            100,
            keys=(k,),
            k_obs=12.25,
            k_hat=7.29,
            unlanded=4,
            outstanding_gb=0.98,
            dynamic_headroom=0.565,
            room=1,
        )
    )
    assert (d.limit, d.reason) == (7, "ledger")


def test_commit_never_sets_a_limit_below_the_floor() -> None:
    c = make(initial=8, floor=3)
    c.commit(1)
    assert c.limit == 3


def test_a_policy_shrink_sets_the_threshold_to_the_new_limit() -> None:
    # no index-pool shrink is a throttle shrink: the controller owns the reaction to a throttle, so a policy shrink is
    # memory or ledger news and the threshold is exactly the new limit (never a looser figure from before the shrink)
    c = make(initial=16)
    c.on_policy_shrink(100.0, 16, 8)
    assert c.growth_threshold == 8
    drive(c, 2, start=105)
    assert [d.limit for d in drive(c, 3, start=120, step=30)] == [9, 10, 11]


def test_the_controller_holds_no_state_to_reach_or_poke() -> None:
    c = make()
    attributes = {name: getattr(c, name) for name in PoolController.__slots__}
    assert all(callable(v) for v in attributes.values())  # closures only, no data
    assert not hasattr(c, "__dict__")
    for name in ("_holdoff", "_limit_value", "_threshold", "L", "holdoff", "ss"):
        assert not hasattr(c, name) or callable(getattr(c, name))
    with pytest.raises(AttributeError):
        c.limit = 3  # type: ignore[misc]
    with pytest.raises(AttributeError):
        c.surprise = 1  # type: ignore[attr-defined]


def test_no_growth_with_every_warm_start_permit_unlanded_and_ample_headroom() -> None:
    # eight warm-start records in use, none landed, the ratio at its prior, plenty of headroom: the old reader grew 8 to 16
    k = KeySignals(share=0.05, admissions=9, zero_wait_admissions=9)
    c = make(initial=8, ceiling=64, landed=False)
    d = c.step(
        sig(
            c,
            5,
            keys=(k,),
            in_use=8,
            unlanded=8,
            warm_unlanded=8,
            k_obs=1.0,
            k_hat=1.0,
            dynamic_headroom=4.0,
        )
    )
    assert (d.limit, d.reason, d.defer) == (8, "landing", False)


def test_no_growth_while_nothing_in_the_pool_has_landed_after_the_first_raise() -> None:
    # every record is a refill (the warm start is long gone) and none has landed: no reading to size a step on
    k = KeySignals(share=0.05, admissions=9, zero_wait_admissions=9)
    c = make(initial=8, ceiling=64)
    d = c.step(
        sig(
            c,
            100,
            keys=(k,),
            in_use=8,
            unlanded=8,
            warm_unlanded=0,
            k_obs=1.0,
            k_hat=1.0,
            dynamic_headroom=4.0,
        )
    )
    assert (d.limit, d.reason) == (8, "landing")
    d = c.step(
        sig(
            c,
            105,
            keys=(k,),
            in_use=8,
            unlanded=7,
            warm_unlanded=0,
            k_obs=1.0,
            k_hat=1.0,
            dynamic_headroom=4.0,
        )
    )
    assert d.reason == "grow"  # one record has landed


def test_one_cut_per_congestion_event_while_the_pool_drains() -> None:
    c = make(initial=24, ceiling=24)
    assert c.step(sig(c, 100, throttles=3, in_use=24)).limit == 18
    # the cut lowers nothing yet: 24 records are still in flight, and the provider keeps throttling the same event
    held = [c.step(sig(c, 105 + 5 * i, throttles=5, in_use=24)).limit for i in range(8)]
    assert held == [18] * 8  # no second cut inside the episode cap (60 s)
    # past the episode cap a pool that is still above its limit and still throttled is cut again
    assert c.step(sig(c, 165, throttles=5, in_use=24)).limit == 13
    # once the pool has drained to its limit, a throttle that persists is a new event
    c = make(initial=24, ceiling=24)
    c.step(sig(c, 100, throttles=3, in_use=24))
    c.step(sig(c, 105, throttles=3, in_use=22))
    c.step(sig(c, 110, throttles=3, in_use=20))
    assert c.step(sig(c, 115, throttles=3, in_use=18)).limit == 13


# ----- a registry raise does not end the warm-start hold -------------------------------------
@pytest.mark.parametrize("registry", [8, 9, 18])
def test_a_registry_raise_does_not_end_the_warm_start_hold(registry: int) -> None:
    # the registry starts above the pool's own size, or the policy raised a pool the controller deferred, while four
    # warm-start records are still landing: whoever raised the pool, nothing grows until they have landed
    k = KeySignals(share=0.05, admissions=9, zero_wait_admissions=9)
    c = make(initial=4, ceiling=64, landed=False)
    d = c.step(
        sig(
            c,
            5,
            keys=(k,),
            registry_limit=registry,
            in_use=registry,
            unlanded=4,
            warm_unlanded=4,
        )
    )
    assert d.reason == "landing" and d.limit == registry, d
    d = c.step(
        sig(
            c,
            10,
            keys=(k,),
            registry_limit=registry,
            in_use=registry,
            unlanded=0,
            warm_unlanded=0,
            new_leads=(3.0,) * 4,
        )
    )
    assert d.reason == "grow"


# ----- recovery after a throttled stretch ----------------------------------------------------
def _incident(c: PoolController, start: float, seconds: int) -> float:
    """A provider that throttles every tick for *seconds*, the pool still above its limit (draining). Returns the end."""
    t = start
    while t < start + seconds:
        c.step(sig(c, t, throttles=4, in_use=c.limit + 3))
        t += 5
    return t


def test_a_throttle_free_window_clears_the_threshold_and_probes_back_to_the_carried_level() -> (
    None
):
    c = make(initial=24, ceiling=24)
    for quiet in range(-95, 100, 5):  # the pool runs 24 through a long clean stretch before the incident
        c.step(sig(c, float(quiet), in_use=c.limit))
    t = _incident(
        c, 100, 400
    )  # a long incident walks the pool down, one cut per episode
    low = c.limit
    assert low < 12 and c.growth_threshold == low
    grows = []
    while t < 600:
        d = c.step(sig(c, t, in_use=c.limit))
        if d.reason == "grow":
            grows.append((t, d.limit, c.growth_threshold))
        t += 5
    assert c.limit >= 22  # back to just under the level it carried before the incident
    assert (
        c.growth_threshold == 22
    )  # a throttle-free stretch lifts the threshold to just under the level it carried
    # additive inside the first throttle-free window, then halving steps toward the carried level
    probe = [limit for (_t, limit, th) in grows if th == 22 and limit <= 22]
    assert probe and len(probe) <= 4, (
        grows
    )  # halving steps up to the target, not one record per tick


def test_a_throttle_while_probing_stops_the_probe_and_lowers_the_aim() -> None:
    c = make(initial=24, ceiling=24)
    t = _incident(c, 100, 400)
    while c.limit < 14 and t < 800:  # probe back up
        c.step(sig(c, t, in_use=c.limit))
        t += 5
    reached = c.limit
    assert 14 <= reached < 24
    c.step(
        sig(c, t + 40, throttles=2, in_use=reached)
    )  # the provider throttles again at this level
    assert c.reason == "rate_throttled" and c.limit < reached
    t += 45
    sizes = []
    for u in range(int(t), int(t) + 300, 5):
        d = c.step(sig(c, u, in_use=c.limit))
        if d.reason == "grow":
            sizes.append(d.limit)
    assert (
        min(c.limit, *sizes) < reached
    )  # it restarts below the level that just throttled
    # no probe past that level: beyond it the pool grows one record at a time
    above = [b for a, b in zip([c.limit, *sizes], sizes, strict=False) if b > reached]
    assert all(
        b - a == 1 for a, b in zip(sizes, sizes[1:], strict=False) if a >= reached
    ), sizes
    assert above == sorted(above)


def test_a_throttle_while_a_memory_cut_drains_is_not_a_second_cut() -> None:
    c = make(initial=24)
    c.step(sig(c, 100, mem_raw=0.85, in_use=24))
    assert c.limit == 12
    assert (
        c.step(sig(c, 105, throttles=3, in_use=24)).limit == 12
    )  # the same event: the pool is still draining


# ----- the probe back runs only after a provider throttle, never after a memory cut ----------
def test_after_a_memory_cut_every_record_unlanded_holds_the_pool() -> None:
    c = make(initial=16)
    c.step(sig(c, 50, new_leads=(40.0,) * 20, keys=(AT_TARGET,)))  # a forty second lead
    c.step(sig(c, 100, mem_raw=0.72))  # a soft cut
    cut = c.limit
    assert cut == 12
    reasons = [
        c.step(sig(c, t, in_use=cut, unlanded=cut)).reason for t in range(105, 400, 5)
    ]
    assert "grow" not in reasons, (
        reasons
    )  # nothing landed, however long ago the cut was


def test_after_a_memory_cut_regrowth_waits_for_the_lead_time_and_goes_one_record_at_a_time() -> (
    None
):
    c = make(initial=16)
    c.step(sig(c, 50, new_leads=(40.0,) * 20, keys=(AT_TARGET,)))
    c.step(sig(c, 100, mem_raw=0.72))
    cut = c.limit
    grows = [
        (t, c.limit)
        for t in range(105, 500, 5)
        if c.step(sig(c, t, in_use=c.limit, unlanded=0)).reason == "grow"
    ]
    assert grows, "the pool never regrew"
    times = [t for t, _ in grows]
    assert all(b - a >= 40 for a, b in zip(times, times[1:], strict=False)), (
        grows
    )  # the lead time between raises
    assert [limit for _, limit in grows][:3] == [
        cut + 1,
        cut + 2,
        cut + 3,
    ]  # one record at a time past the cut


@pytest.mark.parametrize(
    "cut", [{"mem_raw": 0.72}, {"mem_raw": 0.85}, {"room": -6}, {"write_errors": 1}]
)
def test_no_pressure_cut_ever_starts_the_probe(cut: dict[str, object]) -> None:
    # the probe (shorter wait, no nothing-landed hold) belongs to a throttled stretch; a pool cut for any other reason
    # never counts as probing, however long it has been throttle-free
    c = make(initial=16)
    c.step(sig(c, 50, new_leads=(40.0,) * 20, keys=(AT_TARGET,)))
    c.step(sig(c, 100, **cut))
    for t in range(105, 200, 5):
        d = c.step(sig(c, t, in_use=c.limit, unlanded=c.limit))
        assert d.reason != "grow", (t, d)


def test_a_probe_after_a_throttle_still_waits_for_the_warm_start_records() -> None:
    c = make(initial=24, ceiling=24)
    for t in range(100, 500, 5):  # a long incident
        c.step(sig(c, t, throttles=4, in_use=c.limit + 3))
    for t in range(500, 540, 5):  # throttle-free: the probe starts
        c.step(sig(c, t, in_use=c.limit))
    d = c.step(sig(c, 545, in_use=c.limit, warm_unlanded=2, unlanded=2))
    assert d.reason == "landing"


def test_a_throttle_during_a_memory_cuts_drain_is_not_a_second_cut() -> None:
    c = make(initial=24)
    c.step(sig(c, 100, mem_raw=0.85, in_use=24))
    assert c.limit == 12
    held = [c.step(sig(c, 105 + 5 * i, throttles=3, in_use=24)).limit for i in range(6)]
    assert held == [12] * 6


def test_a_throttle_during_a_policy_shrinks_drain_is_not_a_second_cut() -> None:
    c = make(initial=24)
    c.on_policy_shrink(100, 24, 8)
    held = [c.step(sig(c, 105 + 5 * i, throttles=3, in_use=24)).limit for i in range(8)]
    assert held == [8] * 8


# ----- a probe ends at any non-throttle cut, and skips the nothing-landed hold only after a throttle ----
def _pool_probing_back() -> tuple[PoolController, float]:
    """A pool of sixteen that a throttle cut to twelve and that has been throttle-free long enough to probe back."""
    c = make(initial=16, ceiling=64)
    c.step(sig(c, 0, new_leads=(40.0,) * 20, keys=(AT_TARGET,)))
    for t in range(5, 40, 5):
        c.step(
            sig(c, t, keys=(AT_TARGET,))
        )  # throttle-free at sixteen: the level the provider carried
    c.step(sig(c, 40, throttles=1))
    assert c.limit == 12
    t = 45.0
    while (
        t < 75
    ):  # throttle-free: the threshold is lifted and the pool grows back to fourteen of the fifteen it aims at
        c.step(sig(c, t))
        t += 5
    return c, t


def test_a_memory_cut_during_a_probe_ends_the_probe() -> None:
    c, t = _pool_probing_back()
    cut = c.step(sig(c, t, mem_raw=0.72)).limit  # a soft memory cut while probing
    reasons = [
        c.step(sig(c, t + 5 * i, unlanded=c.limit, mem_raw=0.6)).reason
        for i in range(1, 13)
    ]
    assert "grow" not in reasons, (
        cut,
        reasons,
    )  # every record unlanded: nothing grows, the lead time or not


def test_a_policy_shrink_during_a_probe_ends_the_probe() -> None:
    c, t = _pool_probing_back()
    c.on_policy_shrink(t, c.limit, c.limit - 3)
    reasons = [c.step(sig(c, t + 5 * i, unlanded=c.limit)).reason for i in range(1, 13)]
    assert "grow" not in reasons, reasons


def test_a_probe_skips_the_nothing_landed_hold_only_after_a_throttle() -> None:
    # after a throttle the provider's recovery is all that is waited for: records still landing do not hold the probe
    c, t = _pool_probing_back()
    d = c.step(sig(c, t, unlanded=c.limit))
    assert d.reason == "grow", d
    # after a memory cut the same state holds
    c, t = _pool_probing_back()
    c.step(sig(c, t, mem_raw=0.72))
    assert c.step(sig(c, t + 5, unlanded=c.limit)).reason != "grow"


# ----- the throttle-free window is counted from the first tick the pool is seen, and from every change of its limit ----------


def test_a_limit_is_not_credited_before_it_has_run_a_whole_window() -> None:
    c = make(initial=24, ceiling=24, landed=False)
    c.step(sig(c, 0.0, new_leads=(5.0,) * 24, keys=(AT_TARGET,)))  # the first tick: no throttle yet
    assert c.step(sig(c, 5.0, throttles=1)).limit < 24  # a throttle five seconds later
    for t in range(10, 200, 5):  # then a long clean stretch at the cut limit
        c.step(sig(c, float(t), in_use=c.limit))
    assert c.growth_threshold is not None and c.growth_threshold < 22, (
        "the pool never ran 24 through a clean window, so it must not probe back towards it"
    )


def test_a_limit_that_held_a_whole_clean_window_is_credited_and_probed_back_to() -> None:
    c = make(initial=24, ceiling=24, landed=False)
    c.step(sig(c, 0.0, new_leads=(5.0,) * 24, keys=(AT_TARGET,)))
    for t in range(5, 40, 5):  # 24 holds for more than 30 s with no throttle
        c.step(sig(c, float(t), in_use=c.limit))
    t = _incident(c, 40, 300)  # then an incident walks it down
    while t < 600:
        c.step(sig(c, float(t), in_use=c.limit))
        t += 5
    assert c.growth_threshold == 22 and c.limit >= 22


def test_a_limit_that_has_run_only_part_of_a_window_is_not_credited() -> None:
    c = make(initial=12, ceiling=24, landed=False)
    hold = {"keys": (AT_TARGET,)}  # the key is at its target: the pool stays where it is
    c.step(sig(c, 0.0, new_leads=(5.0,) * 12, **hold))
    for t in range(5, 100, 5):  # 12 runs a long clean stretch: it is credited
        c.step(sig(c, float(t), in_use=c.limit, **hold))
    for t in range(100, 110, 5):  # the policy raises the pool to 24, which runs for ten seconds only
        c.step(sig(c, float(t), in_use=24, registry_limit=24, **hold))
    c.step(sig(c, 110.0, in_use=24, registry_limit=24, throttles=1, **hold))  # and then the provider throttles
    for t in range(115, 400, 5):
        c.step(sig(c, float(t), in_use=c.limit, **hold))
    assert c.growth_threshold is not None and c.growth_threshold < 22, "24 never ran a whole window, so it is not a level to aim back at"
