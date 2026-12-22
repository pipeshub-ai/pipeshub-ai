"""The ledger of admitted-but-not-yet-visible memory (``committed_memory``): reservations and how they decay, the admission rule, the
learned ratio, memory other processes freed, and the gate that asks it. Readings are fed by hand."""
from __future__ import annotations

import asyncio

import pytest

from app.services.resource_governor.committed_memory import (
    HORIZON_MAX_SECONDS,
    LEDGER_LEAD_PRIOR_S,
    LINE,
    MAX_COMMITTED_RATIO,
    MIN_COMMITTED_RATIO,
    PRIOR_COMMITTED_RATIO,
    RELIEF_HOLD_SECONDS,
    NoCommittedMemory,
    ReservationLedger,
)
from app.services.resource_governor.gate import AdmissionGate
from app.services.resource_governor.memory_ratio import RatioTracker
from app.services.resource_governor.models import Limits, Pool, ResourceSnapshot
from app.services.resource_governor.registry import LimitRegistry
from tests.support.eventually import until

GIB = 1024 ** 3
LIMIT = 6.5
HEAVY, LIGHT = Pool.INDEX_HEAVY, Pool.INDEX_LIGHT
DECLARED = {HEAVY: 0.15, LIGHT: 0.02}
HORIZON = 2 * LEDGER_LEAD_PRIOR_S  # until five records have landed: 90 s


def _snap(used_gib: float | None) -> ResourceSnapshot:
    used = None if used_gib is None else int(used_gib * GIB)  # None: a probe that could not read the working set
    return ResourceSnapshot(
        cpu_quota=4.0, cpu_utilisation=0.1, cpu_throttled_ratio=0.0, cpu_pressure=0.0, mem_limit_bytes=int(LIMIT * GIB),
        mem_working_set_bytes=used, mem_working_set_raw_bytes=used, source="test",
    )


def _ledger(workers: int = 1, first: float = 3.0) -> ReservationLedger:
    ledger = ReservationLedger(DECLARED, worker_count=workers)
    ledger.observe(_snap(first), 0.0)
    return ledger


# -- RatioTracker ---------------------------------------------------------------------------------------------------------
def test_a_ratio_tracker_rises_at_once_falls_by_a_share_and_stays_inside_its_bounds() -> None:
    tracker = RatioTracker(3.0, low=1.0, high=8.0)
    tracker.raise_to(50.0)
    assert tracker.value == 8.0
    tracker.lower_towards(2.0)
    assert tracker.value == 5.0
    tracker.lower_towards(0.1, share=1.0)
    assert tracker.value == 1.0


def test_the_decaying_update_is_the_readers_rule() -> None:
    tracker = RatioTracker(1.0)
    tracker.update_decaying(4.0, 0.98)
    assert tracker.value == 4.0
    tracker.update_decaying(1.0, 0.98)
    assert tracker.value == pytest.approx(1.0 + 3.0 * 0.98)


# -- reservations ---------------------------------------------------------------------------------------------------------
def test_a_reservation_is_declared_times_the_prior_and_decays_with_the_record_age() -> None:
    ledger = _ledger()
    ledger.reserve(HEAVY, 1, 0.0)
    ledger.observe(_snap(3.0), 0.0)
    whole = int(0.15 * PRIOR_COMMITTED_RATIO * GIB)
    assert ledger.outstanding_bytes(0.0) == whole
    ledger.observe(_snap(3.0), HORIZON / 2)
    assert ledger.outstanding_bytes() == pytest.approx(whole / 2, rel=0.01)
    ledger.observe(_snap(3.0), HORIZON)
    assert ledger.outstanding_bytes() == 0


def test_a_record_admitted_after_the_reading_counts_whole() -> None:
    ledger = _ledger()
    ledger.reserve(HEAVY, 1, 0.0)
    ledger.observe(_snap(3.0), 45.0)
    half = ledger.outstanding_bytes()
    ledger.reserve(HEAVY, 2, 46.0)
    assert ledger.outstanding_bytes() == pytest.approx(half + 0.15 * PRIOR_COMMITTED_RATIO * GIB, abs=2)


def test_release_ends_a_reservation_and_land_does_not() -> None:
    ledger = _ledger()
    ledger.reserve(HEAVY, 1, 0.0)
    ledger.settle(HEAVY, 1, 5.0)  # landed: memory keeps arriving after the first embedding batch
    assert ledger.outstanding_bytes(5.0) > 0
    ledger.settle(HEAVY, 1, 6.0, released=True)
    assert ledger.outstanding_bytes(6.0) == 0
    ledger.settle(HEAVY, 1, 7.0, released=True)  # idempotent


def test_the_horizon_follows_the_lead_time_of_the_pool_and_is_capped() -> None:
    ledger = _ledger()
    for key in range(1, 8):  # seven heavy records land after 5 s: lead 5 s, horizon 10 s; light has no sample
        ledger.reserve(HEAVY, key, 0.0)
        ledger.settle(HEAVY, key, 5.0)
    ledger.reserve(HEAVY, 100, 10.0)
    ledger.reserve(LIGHT, 101, 10.0)
    ledger.observe(_snap(3.0), 10.0)
    ledger.observe(_snap(3.0), 21.0)
    assert ledger.outstanding_bytes() == int(0.02 * PRIOR_COMMITTED_RATIO * GIB * (1 - 11 / HORIZON))  # heavy has decayed to 0 (10 s horizon)
    slow = _ledger()
    for key in range(1, 8):
        slow.reserve(HEAVY, key, 0.0)
        slow.settle(HEAVY, key, 400.0)
    slow.reserve(HEAVY, 100, 400.0)
    slow.observe(_snap(3.0), 400.0)
    slow.observe(_snap(3.0), 400.0 + HORIZON_MAX_SECONDS)
    assert slow.outstanding_bytes() == 0 and HORIZON_MAX_SECONDS == 240.0


def _ledger_with_a_short_lead(first: float = 3.0) -> ReservationLedger:
    """A ledger whose records have said ``land()`` after 5 s seven times: the lead is 5 s and the base horizon 10 s."""
    ledger = _ledger(first=first)
    for key in range(1, 8):
        ledger.reserve(HEAVY, key, 0.0)
        ledger.settle(HEAVY, key, 5.0)
        ledger.settle(HEAVY, key, 5.0, released=True)
    ledger.observe(_snap(first), 6.0)
    for t in (7.0, 8.0, 9.0):
        ledger.observe(_snap(first), t)
    return ledger


def test_the_horizon_follows_memory_that_rises_after_the_records_should_have_landed() -> None:
    ledger = _ledger_with_a_short_lead()
    assert ledger._horizon(HEAVY) == 10.0
    ledger.reserve(HEAVY, 101, 10.0)
    ledger.observe(_snap(3.0), 20.0)
    ledger.observe(_snap(3.5), 35.0)  # the record is 25 s old, 15 s past its horizon, and memory still rises with nothing younger to explain it
    assert ledger._horizon(HEAVY) == pytest.approx(2.0 * 25.0)
    ledger.observe(_snap(3.5), 50.0)  # flat
    assert ledger._horizon(HEAVY) == 10.0


def test_a_rise_the_younger_records_can_explain_does_not_lengthen_the_horizon() -> None:
    ledger = _ledger_with_a_short_lead()
    ledger.reserve(HEAVY, 101, 10.0)
    ledger.observe(_snap(3.0), 20.0)
    ledger.reserve(HEAVY, 102, 28.0)  # a record inside its horizon: its reservation (0.45 GiB) can explain a rise of 0.4 GiB
    ledger.observe(_snap(3.4), 35.0)
    assert ledger._horizon(HEAVY) == 10.0


def test_a_pool_without_a_declared_size_reserves_nothing_and_is_never_refused() -> None:
    ledger = _ledger(first=6.4)
    ledger.reserve(Pool.HEAVY_PARSE, 1, 0.0)
    assert ledger.outstanding_bytes(0.0) == 0
    assert ledger.admits(Pool.HEAVY_PARSE, 0.0)


# -- admission ------------------------------------------------------------------------------------------------------------
def test_admits_refuses_when_resident_plus_outstanding_plus_the_record_pass_the_line() -> None:
    ledger = _ledger(first=LINE * LIMIT - 0.6)  # 0.6 GiB of room; a heavy record reserves 0.45
    assert ledger.admits(HEAVY, 0.0)
    ledger.reserve(HEAVY, 1, 0.0)
    assert not ledger.admits(HEAVY, 0.0)
    assert ledger.admits(LIGHT, 0.0)  # 0.15 GiB left, a light record reserves 0.06


def test_admits_splits_the_room_between_workers() -> None:
    one, four = _ledger(1, first=5.0), _ledger(4, first=5.0)
    assert one.admits(HEAVY, 0.0)
    assert not four.admits(HEAVY, 0.0)  # 0.85 GiB of room: 0.21 each is under 0.45


def test_without_a_reading_nothing_is_refused() -> None:
    assert ReservationLedger(DECLARED).admits(HEAVY, 0.0)


# -- learning -------------------------------------------------------------------------------------------------------------
def test_the_first_cohort_is_sized_from_how_fast_memory_still_rises() -> None:
    ledger = _ledger(first=3.0)
    for key in (1, 2):
        ledger.reserve(HEAVY, key, 0.0)
    ledger.observe(_snap(4.0), 5.0)  # 1.0 GiB in 5 s from two records still landing
    assert ledger.ratio > PRIOR_COMMITTED_RATIO
    assert ledger.ratio <= MAX_COMMITTED_RATIO
    assert ledger.outstanding_bytes() >= int(1.0 * GIB)  # at least what they put on in the last interval, carried on


def test_a_flat_reading_sizes_the_cohort_and_a_young_one_can_only_lower_it_half_way() -> None:
    ledger = _ledger(first=3.0)
    for key in (1, 2):
        ledger.reserve(HEAVY, key, 0.0)
    ledger.observe(_snap(3.0 + 2 * 0.15), 5.0)  # rising a little
    ledger.observe(_snap(3.0 + 2 * 0.15), 20.0)  # flat, but the records are 20 s old of a 90 s horizon
    assert ledger.ratio > MIN_COMMITTED_RATIO  # not set to 1.0 at once


def test_the_ratio_never_exceeds_its_cap_and_is_not_taught_by_a_release() -> None:
    ledger = _ledger(first=3.0)
    for key in range(1, 6):
        ledger.reserve(HEAVY, key, 0.0)
    ledger.observe(_snap(3.0 + 6.0), 100.0)
    assert ledger.ratio == MAX_COMMITTED_RATIO
    for key in range(1, 5):
        ledger.settle(HEAVY, key, 100.0, released=True)
    ledger.observe(_snap(9.0), 115.0)
    assert ledger.ratio == MAX_COMMITTED_RATIO
    assert ledger.outstanding_bytes() == 0


def test_a_reader_prices_the_same_records_at_its_own_lower_ratio() -> None:
    ledger = _ledger()
    ledger.reserve(HEAVY, 1, 0.0)
    ledger.observe(_snap(3.0), 0.0)
    assert ledger.outstanding_bytes(ratio=1.0) == pytest.approx(ledger.outstanding_bytes() / PRIOR_COMMITTED_RATIO, rel=0.01)
    assert ledger.outstanding_bytes(ratio=99.0) == ledger.outstanding_bytes()  # never above the ledger's own


# -- memory other processes freed ----------------------------------------------------------------------------------------
def _with_a_record_ever(ledger: ReservationLedger) -> None:
    ledger.reserve(HEAVY, 99, 0.0)
    ledger.settle(HEAVY, 99, 0.0, released=True)
    for t in (1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0):  # the release's own readings pass
        ledger.observe(_snap(5.0), t)


def test_memory_another_process_freed_is_held_for_the_hold_time_then_dropped() -> None:
    ledger = _ledger(first=5.0)
    _with_a_record_ever(ledger)
    ledger.observe(_snap(2.5), 10.0)
    assert ledger._holds_bytes(10.0) == int(2.5 * GIB)
    assert ledger._holds_bytes(10.0 + RELIEF_HOLD_SECONDS - 1) == int(2.5 * GIB)
    assert ledger._holds_bytes(10.0 + RELIEF_HOLD_SECONDS) == 0


def test_memory_that_comes_back_is_no_longer_held() -> None:
    ledger = _ledger(first=5.0)
    _with_a_record_ever(ledger)
    ledger.observe(_snap(3.0), 10.0)
    assert ledger._holds_bytes(10.0) == int(2.0 * GIB)
    ledger.observe(_snap(5.0), 20.0)
    assert ledger._holds_bytes(20.0) == 0


def test_a_fall_that_the_process_released_itself_is_not_relief() -> None:
    ledger = _ledger(first=3.0)
    for key in (1, 2):
        ledger.reserve(HEAVY, key, 0.0)
    ledger.observe(_snap(4.0), 20.0)
    ledger.settle(HEAVY, 1, 21.0, released=True)
    ledger.settle(HEAVY, 2, 21.0, released=True)
    ledger.observe(_snap(3.0), 30.0)  # fell by 1.0 GiB; the two released were reserved 0.9 GiB between them: only 0.1 is others'
    assert ledger._holds_bytes(30.0) == 0


def test_a_fall_after_the_process_released_memory_is_held_in_full() -> None:
    ledger = _ledger(first=3.0)
    for key in (1, 2):
        ledger.reserve(HEAVY, key, 0.0)
    ledger.observe(_snap(4.0), 20.0)  # the rise teaches a ratio of about 6.7: a released heavy record was reserved about 1 GiB
    ledger.settle(HEAVY, 1, 21.0, released=True)
    ledger.observe(_snap(3.1), 30.0)  # 0.9 GiB leaves: the release's own memory, explained, no hold
    assert ledger._holds_bytes(30.0) == 0
    ledger.observe(_snap(2.1), 40.0)  # another process frees a whole GiB; only 0.1 GiB of the release's balance is left to excuse it
    assert ledger._holds_bytes(40.0) == pytest.approx(0.9 * GIB, rel=0.02)


def test_a_small_fall_is_noise() -> None:
    ledger = _ledger(first=3.0)
    _with_a_record_ever(ledger)
    ledger.observe(_snap(4.95), 10.0)
    assert ledger._holds_bytes(10.0) == 0


def test_a_governor_that_never_admitted_an_index_record_holds_nothing() -> None:
    ledger = _ledger(first=5.0)
    ledger.observe(_snap(2.0), 10.0)
    assert ledger._holds_bytes(10.0) == 0


# -- the gate -------------------------------------------------------------------------------------------------------------
class _Clock:
    """One clock for a gate and the readings fed to its ledger."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _gate(ledger: ReservationLedger, limit: int = 8, floor: int = 2, clock: _Clock | None = None) -> AdmissionGate:
    kw = {} if clock is None else {"clock": clock}
    return AdmissionGate(HEAVY, LimitRegistry(Limits(values=dict.fromkeys(Pool, limit))), committed=ledger, floor=floor, **kw)


@pytest.mark.asyncio
async def test_the_gate_never_refuses_below_its_floor_and_then_refuses_with_head_block_memory() -> None:
    ledger = _ledger(first=LINE * LIMIT - 0.2)
    clock = _Clock()
    gate = _gate(ledger, clock=clock)
    assert await gate.acquire(timeout=0) is not None
    assert await gate.acquire(timeout=0) is not None  # the floor
    waiter = asyncio.ensure_future(gate.acquire(timeout=5 * RELIEF_HOLD_SECONDS))  # longer than the simulated hold: the grant is not a late one
    assert await until(lambda: gate.head_block == "memory")
    assert not waiter.done()
    ledger.observe(_snap(1.0), 1.0)  # memory another process held is gone: room opens, and the fall is held for RELIEF_HOLD_SECONDS
    calls = []
    original = ledger.admits
    ledger.admits = lambda pool, now: calls.append(now) or original(pool, now)  # type: ignore[method-assign]
    clock.t = 1.0
    gate.wake()
    assert await until(lambda: 1.0 in calls)  # a new admission check made while the hold is active
    assert gate.head_block == "memory"
    assert not waiter.done()  # still inside the hold: the gate refuses (it did not, on a clock far past the reading's)
    clock.t = 1.0 + RELIEF_HOLD_SECONDS + 1.0
    gate.wake()
    assert await asyncio.wait_for(waiter, 3) is not None


@pytest.mark.asyncio
async def test_the_gate_settles_on_land_and_on_release_and_a_gate_without_a_ledger_admits_as_before() -> None:
    ledger = _ledger()
    gate = _gate(ledger)
    a, b = await gate.acquire(), await gate.acquire()
    assert ledger.outstanding_bytes(0.0) > 0
    a.land()
    assert ledger.outstanding_bytes(0.0) > 0  # landing does not end it
    gate.release(permit=a)
    gate.release(permit=b)
    assert ledger.outstanding_bytes(0.0) == 0
    plain = AdmissionGate(HEAVY, LimitRegistry(Limits(values=dict.fromkeys(Pool, 3))))
    assert [await plain.acquire(timeout=0) is not None for _ in range(3)] == [True] * 3
    assert NoCommittedMemory().admits(HEAVY, 0.0)


# -- pins found by mutation (design review of the implementation) ----------------------------------------------------------
def test_memory_still_rising_is_carried_on_even_when_the_reservations_have_decayed() -> None:
    ledger = _ledger(first=3.0)
    ledger.reserve(HEAVY, 1, 0.0)
    ledger.reserve(HEAVY, 2, 0.0)
    ledger.observe(_snap(3.0), 70.0)
    ledger.reserve(HEAVY, 3, 80.0)
    ledger.observe(_snap(3.6), 85.0)  # 0.6 GiB in 15 s, the reservations of the old records are almost spent
    assert ledger.outstanding_bytes() >= int(1.0 * GIB)  # 0.04 GiB/s carried on for half the mean age, not just what is left of the decay


def test_memory_still_rising_is_carried_on_only_for_the_records_still_held() -> None:
    """The carried-on rise belongs to the records the reading saw: once they are released, their memory leaves, it does not keep arriving."""
    ledger = _ledger(first=3.0)
    for key in range(4):
        ledger.reserve(HEAVY, key, 1.0)
    ledger.observe(_snap(3.2), 10.0)
    ledger.observe(_snap(3.8), 20.0)  # rising fast: the rise is carried on
    carried = ledger.outstanding_bytes()
    assert carried > 0
    ledger.settle(HEAVY, 0, 21.0, released=True)
    ledger.settle(HEAVY, 1, 21.0, released=True)
    assert ledger.outstanding_bytes() <= carried // 2 + 1  # half the records gone: at most half the carried rise left
    ledger.settle(HEAVY, 2, 21.0, released=True)
    ledger.settle(HEAVY, 3, 21.0, released=True)
    assert ledger.outstanding_bytes() == 0  # nothing admitted is still held: nothing is still to come
    assert ledger.admits(HEAVY, 21.0)


def test_two_workers_in_one_cgroup_learn_half_the_ratio_from_the_same_rise() -> None:
    one, two = _ledger(1, first=3.0), _ledger(2, first=3.0)
    for ledger in (one, two):
        ledger.reserve(HEAVY, 1, 0.0)
        ledger.reserve(HEAVY, 2, 0.0)
        ledger.observe(_snap(4.0), 5.0)
    assert one.ratio == pytest.approx(2 * two.ratio, rel=0.01)
    assert two.ratio > PRIOR_COMMITTED_RATIO


def test_the_ledgers_lead_prior_is_45_seconds_and_so_is_the_first_horizon() -> None:
    assert LEDGER_LEAD_PRIOR_S == 45.0
    ledger = _ledger()
    assert ledger._horizon(HEAVY) == 90.0


def test_the_build_time_reading_counts_from_the_governors_clock() -> None:
    """The service's clock is time.monotonic, not 0 at start: a first cohort is sized as well on a clock that starts at 50,000 s."""
    base = 50_000.0
    ledger = ReservationLedger(DECLARED)
    ledger.observe(_snap(3.0), base)
    ledger.reserve(HEAVY, 1, base)
    ledger.reserve(HEAVY, 2, base)
    ledger.observe(_snap(4.0), base + 5.0)
    assert ledger.ratio > PRIOR_COMMITTED_RATIO


@pytest.mark.asyncio
async def test_an_index_permit_cannot_be_released_without_the_permit_it_was_granted() -> None:
    """The ledger keys a reservation by its permit: a release that does not name it is refused before anything changes (no slot returned, no
    completion counted, the reservation kept), so a retry with the right permit returns the slot once. A pool that reserves nothing (a parse
    pool) still releases by count."""
    ledger = _ledger()
    gate = _gate(ledger)
    first, second = await gate.acquire(), await gate.acquire()
    assert first is not None and second is not None
    held = ledger.outstanding_bytes(0.0)
    other = await _gate(_ledger()).acquire()
    for given in (None, other):  # no permit, then another gate's
        with pytest.raises(TypeError):
            gate.release(permit=given)
        assert gate.in_use == 2  # the second holder is still counted
        assert ledger.outstanding_bytes(0.0) == held  # and both reservations are kept
        assert gate.drain_demand().completions == 0
    gate.release(permit=first)
    assert gate.in_use == 1
    assert ledger.outstanding_bytes(0.0) < held
    gate.release(permit=second)
    assert gate.in_use == 0 and ledger._open == {}
    parse = AdmissionGate(Pool.LIGHT_PARSE, LimitRegistry(Limits(values=dict.fromkeys(Pool, 3))), committed=_ledger())
    assert await parse.acquire() is not None
    parse.release()
    assert parse.in_use == 0


def test_memory_still_rising_is_carried_on_when_the_ratio_is_low_and_the_reservations_have_decayed() -> None:
    ledger = _ledger_with_a_short_lead()
    ledger._ratio.lower_towards(MIN_COMMITTED_RATIO, share=1.0)  # records are sized at their declared size: the reservations are small
    ledger._sized = True  # and the first cohort is done, so the rise cannot raise the ratio again
    ledger.reserve(HEAVY, 101, 10.0)
    ledger.reserve(HEAVY, 102, 10.0)
    ledger.observe(_snap(3.0), 20.0)
    ledger.observe(_snap(3.6), 35.0)  # 0.6 GiB in 15 s from two records 25 s old
    assert ledger.outstanding_bytes() >= int(0.4 * GIB)  # 0.04 GiB/s carried on for half their age; what is left of the reservations is 0.15 GiB


def test_the_governors_build_time_reading_is_stamped_with_its_own_clock() -> None:
    import logging

    from app.services.resource_governor.controller import ResourceGovernor

    snapshot = _snap(3.0)

    class Probe:
        def snapshot(self) -> ResourceSnapshot:
            return snapshot

    governor = ResourceGovernor(logger=logging.getLogger("committed-clock"), probe=Probe(), env_index=24, clock=lambda: 50_000.0, jitter=0.0)
    try:
        assert governor._committed._read_at == 50_000.0
    finally:
        governor.close()


# -- pins of the delta (the mutants a design review found alive) -----------------------------------------------------------
def test_the_ratio_is_read_per_worker_after_the_first_cohort() -> None:
    one, two = _ledger_with_a_short_lead(), _ledger_with_a_short_lead()
    two._workers = 2
    for ledger in (one, two):
        ledger._sized = True
        ledger.reserve(HEAVY, 201, 10.0)
        ledger.observe(_snap(3.0), 25.0)
        ledger.observe(_snap(3.0 + 1.0), 60.0)  # the records are past their horizon: the ratio is read off what they hold
    assert one.ratio == pytest.approx(2 * two.ratio, rel=0.05)  # the cgroup's memory above the base is shared between the workers


def test_the_learner_reads_young_on_the_lead_time_horizon_not_the_lengthened_one() -> None:
    ledger = _ledger_with_a_short_lead()
    ledger._sized = True
    ledger.reserve(HEAVY, 101, 10.0)
    ledger.reserve(HEAVY, 102, 10.0)
    ledger.observe(_snap(3.0), 20.0)
    ledger.observe(_snap(4.2), 35.0)  # rising: the horizon is lengthened to 50 s, but the records are 25 s old, past the 10 s lead-time horizon
    assert ledger._horizon(HEAVY) > 10.0
    assert ledger.ratio >= 3.9  # the reading of 1.2 GiB over two records of 0.15 GiB was read (4.0), not skipped as "young"


def test_the_horizon_follows_a_rise_the_younger_records_cannot_explain_even_with_a_record_admitted_in_the_interval() -> None:
    ledger = _ledger_with_a_short_lead()
    ledger.reserve(HEAVY, 101, 10.0)
    ledger.observe(_snap(3.0), 20.0)
    ledger.reserve(HEAVY, 102, 34.0)  # a record admitted in the interval: its reservation spread over its horizon explains 0.45 GiB, not 1.0
    ledger.observe(_snap(4.0), 35.0)
    assert ledger._horizon(HEAVY) == pytest.approx(2.0 * 25.0)  # the overdue rule, not the "nothing admitted" one


def ledger_of(gate: AdmissionGate) -> ReservationLedger:
    return gate._committed  # type: ignore[return-value]


def test_a_worker_carries_on_its_share_of_the_cgroups_rise_not_the_whole_of_it() -> None:
    one, two = _ledger_with_a_short_lead(), _ledger_with_a_short_lead()
    two._workers = 2
    for ledger in (one, two):
        ledger.reserve(HEAVY, 101, 10.0)
        ledger.observe(_snap(3.0), 20.0)
        ledger.observe(_snap(3.6), 35.0)
    assert one._extra == pytest.approx(2 * two._extra)  # its outstanding is charged against its share of the room, so the rise it carries is its share too


def _sized_at(ratio: float, records: int, base: float) -> ReservationLedger:
    """A ledger past its first cohort at *ratio*, with *records* heavy records admitted at 0 s and the cgroup at *base* without them."""
    ledger = _ledger(first=base)
    for key in range(1, records + 1):
        ledger.reserve(HEAVY, key, 0.0)
    ledger._sized = True
    ledger._ratio.value = ratio
    ledger.observe(_snap(base + records * DECLARED[HEAVY] * ratio), 90.0)
    return ledger


@pytest.mark.parametrize("release_each_sample", [False, True])
def test_a_higher_cost_is_learned_while_records_are_released_every_sample(release_each_sample) -> None:
    ledger = _sized_at(1.5, records=6, base=1.0)
    live, t = 6, 90.0
    for _ in range(5):
        t += 15.0
        if release_each_sample:
            ledger.settle(HEAVY, live, t - 1.0, released=True)
            live -= 1
        ledger.observe(_snap(1.0 + live * DECLARED[HEAVY] * 6.0), t)  # what each record holds has stepped up to 6x declared
    assert ledger.ratio == pytest.approx(6.0, rel=0.05)


def _released_every_sample_with_the_bytes_draining(stays_for: int, ratio: float = 6.0) -> tuple[ReservationLedger, float, float, list[float]]:
    """Eight records at 6x declared and a ledger whose ratio is *ratio*, one record released every sample; each released record's bytes stay
    in the reading for *stays_for* samples before they leave. Returns the ledger, the time and the reading after the last release has
    drained, and the ratio after every reading."""
    ledger = _ledger(first=1.0)
    for key in range(1, 9):
        ledger.reserve(HEAVY, key, 0.0)
    ledger._sized = True
    ledger._ratio.value = ratio
    held = DECLARED[HEAVY] * 6.0
    live, t, draining, ratios = 8, 90.0, [], []
    raw = 1.0 + live * held
    ledger.observe(_snap(raw), t)
    for _ in range(6):
        t += 15.0
        ledger.settle(HEAVY, live, t - 1.0, released=True)
        live -= 1
        draining = [n - 1 for n in draining if n > 1] + [stays_for]
        raw = 1.0 + live * held + len(draining) * held
        ledger.observe(_snap(raw), t)
        ratios.append(ledger.ratio)
    for _ in range(stays_for):
        t += 15.0
        draining = [n - 1 for n in draining if n > 1]
        raw = 1.0 + live * held + len(draining) * held
        ledger.observe(_snap(raw), t)
        ratios.append(ledger.ratio)
    return ledger, t, raw, ratios


@pytest.mark.parametrize("stays_for", [1, 2, 3])
def test_bytes_of_a_released_record_still_in_the_reading_do_not_raise_the_ratio(stays_for: int) -> None:
    ledger, _, _, _ = _released_every_sample_with_the_bytes_draining(stays_for)
    assert ledger.ratio == pytest.approx(6.0, rel=0.05)


@pytest.mark.parametrize("stays_for", [1, 2, 3])
def test_a_ratio_above_the_cost_is_not_lowered_below_it_by_released_bytes_still_in_the_reading(stays_for: int) -> None:
    """A release excuses a fall at the ratio (8 here), but only the bytes the records were seen to hold (6x) are still in the reading."""
    _, _, _, ratios = _released_every_sample_with_the_bytes_draining(stays_for, ratio=8.0)
    assert min(ratios) >= 6.0 * 0.99


@pytest.mark.parametrize("ratio", [6.0, 8.0])
@pytest.mark.parametrize("stays_for", [1, 2, 3])
def test_a_fall_another_process_makes_after_released_bytes_drained_is_still_held(stays_for: int, ratio: float) -> None:
    ledger, t, raw, _ = _released_every_sample_with_the_bytes_draining(stays_for, ratio)
    base = ledger._base
    ledger.observe(_snap(raw - 1.0), t + 15.0)  # another process lets 1 GiB go: no release of this process explains it
    # A release excuses a fall at the ratio. With the ratio above the cost, the part of the excuse above the bytes the record held (its
    # premium) was never in the reading, and what is left of it within RELEASE_NET_READINGS still excuses a fall of someone else's.
    short = 0.0 if ratio == 6.0 else 0.08 * GIB
    assert 1.0 * GIB - short - 0.02 * GIB <= ledger._holds_bytes(t + 15.0) <= 1.0 * GIB + 2
    assert 1.0 * GIB - short - 0.02 * GIB <= base - ledger._base <= 1.0 * GIB + 2


def _a_pool_turning_over_every_sample(samples: int, *, ramp: bool) -> list[float]:
    """Six records at 6x declared, one released and one replacement admitted every sample; each release's bytes stay in the reading
    for three samples. *ramp*: a record's memory rises linearly to 6x over the 90 s horizon, else it holds 6x from its admission."""
    ledger = _ledger(first=1.0)
    admitted = dict.fromkeys(range(1, 7), 0.0)
    for key in admitted:
        ledger.reserve(HEAVY, key, 0.0)
    ledger._sized = True
    ledger._ratio.value = 6.0

    def holds(age: float) -> float:
        return DECLARED[HEAVY] * 6.0 * (min(1.0, age / HORIZON) if ramp else 1.0)

    t, key, draining, ratios = 90.0, 7, [], []
    ledger.observe(_snap(1.0 + sum(holds(t - a) for a in admitted.values())), t)
    for _ in range(samples):
        t += 15.0
        oldest = min(admitted, key=admitted.get)
        ledger.settle(HEAVY, oldest, t - 1.0, released=True)
        gone = holds(t - 1.0 - admitted.pop(oldest))
        ledger.reserve(HEAVY, key, t - 1.0)
        admitted[key] = t - 1.0
        key += 1
        draining = [(n - 1, b) for n, b in draining if n > 1] + [(3, gone)]
        ledger.observe(_snap(1.0 + sum(holds(t - a) for a in admitted.values()) + sum(b for _, b in draining)), t)
        ratios.append(ledger.ratio)
    return ratios


def test_a_replacement_that_lands_over_its_horizon_does_not_raise_the_ratio() -> None:
    assert max(_a_pool_turning_over_every_sample(16, ramp=True)) <= 6.0 * 1.01


def test_a_replacement_that_holds_its_size_at_once_is_read_at_its_declared_size_not_the_cap() -> None:
    """A record admitted since the last reading is taken to hold its declared size (``observed_ratio``, for the learner as for the record
    tick): a replacement that already holds 6x reads one record's 5x too high over the five read, (5.4 - 0.15) / 0.75 = 7, not the cap.
    This pins that bias at its value: a reader that learns what a fresh record holds should lower the expected 7.0 here."""
    ratios = _a_pool_turning_over_every_sample(16, ramp=False)
    assert max(ratios) == pytest.approx(7.0, rel=0.01)
    assert max(ratios) < MAX_COMMITTED_RATIO


def test_memory_another_process_freed_and_took_back_while_records_are_open_stays_off_the_base_until_none_is() -> None:
    """The records have had their whole horizon, and 2 GiB goes and comes back. The reading does not say whose the rise is (a record that
    outgrew the learned ratio rises the same way), so it stays off the base while a record is open, and the ratio errs high within its
    bound. Once none is open the base is the reading again."""
    ledger = _sized_at(2.0, records=2, base=4.0)
    held = 4.0 + 2 * DECLARED[HEAVY] * 2.0
    ledger.observe(_snap(held - 2.0), 105.0)  # another process lets 2 GiB go
    assert ledger._holds_bytes(105.0) == int(2.0 * GIB)
    ledger.observe(_snap(held), 120.0)  # and takes it back
    assert ledger._holds_bytes(120.0) == 0
    assert ledger._base == pytest.approx(2.0 * GIB, abs=2)
    assert 2.0 < ledger.ratio <= MAX_COMMITTED_RATIO
    ledger.settle(HEAVY, 1, 130.0, released=True)
    ledger.settle(HEAVY, 2, 130.0, released=True)
    ledger.observe(_snap(4.0), 135.0)
    assert ledger._base == 4 * GIB


@pytest.mark.parametrize(("fall_at", "back_at"), [(45.0, 60.0), (75.0, 90.0)])
def test_memory_taken_back_while_the_records_are_still_due_stays_off_the_base_while_they_are_open(fall_at: float, back_at: float) -> None:
    """Ratio 2.0, base 4 GiB, two heavy records still inside their horizon: 2 GiB goes and comes back 15 s later. The records may own any
    part of that rise, so none of it goes back on the base. Time alone does not give it back: it stays off the base, and the ratio errs
    high, until no record is open (then the base is reset)."""
    ledger = _ledger(first=4.0)
    for key in (1, 2):
        ledger.reserve(HEAVY, key, 0.0)
    ledger._sized = True
    ledger._ratio.value = 2.0
    held = 4.0 + 2 * DECLARED[HEAVY] * 2.0
    ledger.observe(_snap(held), fall_at - 15.0)
    ledger.observe(_snap(held - 2.0), fall_at)  # another process lets 2 GiB go
    assert ledger._base == pytest.approx(2.0 * GIB, abs=2)
    ledger.observe(_snap(held), back_at)  # and takes it back, with part of the rise possibly the records'
    assert ledger._holds_bytes(back_at) == 0
    assert ledger._base == pytest.approx(2.0 * GIB, abs=2)
    for t in range(int(back_at) + 15, 300, 15):  # the reservations have decayed to nothing; the records are still open and the reading flat
        ledger.observe(_snap(held), float(t))
    assert ledger._base == pytest.approx(2.0 * GIB, abs=2)
    assert ledger.ratio >= 2.0
    ledger.settle(HEAVY, 1, 300.0, released=True)
    ledger.settle(HEAVY, 2, 300.0, released=True)
    ledger.observe(_snap(4.0), 315.0)  # none open: the base is reset to the reading
    assert ledger._base == 4 * GIB


def test_memory_that_stays_freed_while_the_records_ramp_is_not_given_to_the_base_when_the_reservations_run_out() -> None:
    """Ratio 2.0, base 4 GiB, two heavy records. Another process frees 2 GiB at 45 s and does not take it back; the records go on to
    6x of their declared size. The rise the hold gives back is the records' own: once their reservations have decayed it must not be put
    on the base, or the later admissions are priced at 2x instead of the cost the records reached."""
    ledger = _ledger(first=4.0)
    for key in (1, 2):
        ledger.reserve(HEAVY, key, 0.0)
    ledger._sized = True
    ledger._ratio.value = 2.0
    ramp = 2 * DECLARED[HEAVY]
    ledger.observe(_snap(4.0 + ramp * 2.0), 30.0)
    ledger.observe(_snap(4.0 + ramp * 2.0 - 2.0), 45.0)  # 2 GiB freed by another process, and it stays freed
    for t, ratio_now in ((60.0, 3.0), (75.0, 4.0), (90.0, 5.0), (105.0, 6.0)):
        ledger.observe(_snap(2.0 + ramp * ratio_now), t)  # the records' memory ramps up inside the freed room
    for t in range(120, 400, 15):
        ledger.observe(_snap(2.0 + ramp * 6.0), float(t))
    assert ledger.ratio >= 5.5, ledger.ratio


@pytest.mark.parametrize("reached", [4.0, 6.0])
def test_memory_that_stays_freed_while_the_records_ramp_in_one_reading_is_not_given_to_the_base(reached: float) -> None:
    """As above, but the records reach their cost in one reading. The rise is more than their reservations at the learned ratio, and
    all of it is theirs: none of it may go on the base while they are open, or the ratio settles below what they hold."""
    ledger = _ledger(first=4.0)
    for key in (1, 2):
        ledger.reserve(HEAVY, key, 0.0)
    ledger._sized = True
    ledger._ratio.value = 2.0
    ramp = 2 * DECLARED[HEAVY]
    ledger.observe(_snap(4.0 + ramp * 2.0), 30.0)
    ledger.observe(_snap(4.0 + ramp * 2.0 - 2.0), 45.0)  # 2 GiB freed by another process, and it stays freed
    for t in range(60, 400, 15):
        ledger.observe(_snap(2.0 + ramp * reached), float(t))
    assert ledger._base == pytest.approx(2.0 * GIB, abs=2)
    assert ledger.ratio >= reached - 0.5, ledger.ratio


def test_a_rise_the_records_admitted_since_can_explain_is_not_given_back_to_the_others() -> None:
    ledger = _ledger(first=5.0)
    _with_a_record_ever(ledger)
    ledger.observe(_snap(3.0), 10.0)  # another process lets 2 GiB go
    assert ledger._base == 3 * GIB
    for key in (1, 2):
        ledger.reserve(HEAVY, key, 10.0)  # 0.9 GiB due from them at the prior ratio
    ledger.observe(_snap(3.9), 11.0)  # it may be theirs, as much as it may be the others' taking memory back
    assert ledger._holds_bytes(11.0) == pytest.approx(1.1 * GIB, abs=2)
    assert ledger._base == 3 * GIB


def test_the_release_of_a_record_admitted_after_the_last_reading_does_not_excuse_an_unrelated_fall() -> None:
    ledger = _ledger(first=3.0)
    _with_a_record_ever(ledger)
    ledger.observe(_snap(5.0), 10.0)
    ledger.reserve(HEAVY, 7, 11.0)  # admitted after the reading ...
    ledger.settle(HEAVY, 7, 12.0, released=True)  # ... and gone before the next: no reading held it
    ledger.observe(_snap(4.6), 20.0)  # another process frees 0.4 GiB
    assert ledger._holds_bytes(20.0) == pytest.approx(0.4 * GIB, abs=2)
    assert ledger._base == pytest.approx(4.6 * GIB, abs=2)


def test_a_release_of_a_record_admitted_after_the_last_reading_excuses_what_the_next_reading_shows_of_it() -> None:
    ledger = _ledger(first=3.0)
    ledger.observe(_snap(3.0), 10.0)
    ledger.reserve(HEAVY, 7, 11.0)
    ledger.observe(_snap(3.1), 15.0)  # it holds 0.1 GiB by now
    ledger.settle(HEAVY, 7, 16.0, released=True)
    ledger.observe(_snap(3.0), 25.0)  # and gives it back: its own, no relief
    assert ledger._holds_bytes(25.0) == 0


def test_a_record_admitted_after_the_reading_that_shows_memory_before_it_is_released_excuses_the_fall() -> None:
    ledger = _ledger(first=3.0)
    ledger.observe(_snap(3.0), 10.0)
    ledger.reserve(HEAVY, 7, 11.0)
    ledger.settle(HEAVY, 7, 12.0, released=True)  # released before any reading saw it
    ledger.observe(_snap(3.4), 20.0)  # the memory it left behind shows in the next reading
    ledger.observe(_snap(3.0), 30.0)  # and goes
    assert ledger._holds_bytes(30.0) == 0


def test_a_record_held_past_the_leak_age_of_the_old_bound_is_still_there_when_its_permit_is_released() -> None:
    """A PDF record holds its permit up to its 5400 s budget: a reading after 900 s must not forget it, or its release explains no fall."""
    ledger = _ledger(first=3.0)
    _with_a_record_ever(ledger)
    ledger.reserve(HEAVY, 1, 0.0)
    ledger.observe(_snap(5.4), 1000.0)
    ledger.observe(_snap(5.4), 5000.0)
    assert (HEAVY, 1) in ledger._open
    ledger.settle(HEAVY, 1, 5400.0, released=True)
    ledger.observe(_snap(5.0), 5410.0)  # its memory leaves with it
    assert ledger._holds_bytes(5410.0) == 0


# -- review round: bounded history, blind readings, saved horizons, read-only admission -----------------------------------------
def test_a_release_before_the_first_reading_is_not_kept_and_blind_readings_keep_the_history_bounded() -> None:
    from app.services.resource_governor.committed_memory import MAX_RELEASED_KEPT

    ledger = ReservationLedger(DECLARED)
    ledger.reserve(HEAVY, 0, 0.0)
    ledger.settle(HEAVY, 0, 1.0, released=True)  # no reading yet: nothing to excuse
    assert ledger._released == []
    ledger.observe(_snap(3.0), 2.0)
    for key in range(1, MAX_RELEASED_KEPT + 500):  # the probe goes blind and records keep completing
        ledger.reserve(HEAVY, key, 3.0)
        ledger.settle(HEAVY, key, 3.0, released=True)
        ledger.observe(_snap(None), 3.0)
    assert len(ledger._released) == MAX_RELEASED_KEPT


def test_a_blind_reading_does_not_forget_an_open_record_past_the_leak_age() -> None:
    from app.services.resource_governor.committed_memory import LEAK_SECONDS

    ledger = _ledger(first=LINE * LIMIT - 0.5)
    ledger.reserve(HEAVY, 1, 0.0)
    ledger.observe(_snap(None), LEAK_SECONDS + 1.0)
    assert (HEAVY, 1) in ledger._open  # still held: nothing confirmed it gone
    assert ledger.outstanding_bytes() > 0
    assert not ledger.admits(HEAVY, LEAK_SECONDS + 1.0)  # and still charged against the room the last reading left
    ledger.observe(_snap(LINE * LIMIT - 0.5), LEAK_SECONDS + 2.0)  # a reading confirms it: the leak is dropped
    assert (HEAVY, 1) not in ledger._open


def test_a_lead_sample_that_lands_between_readings_does_not_shorten_an_older_records_horizon() -> None:
    ledger = _ledger()
    ledger.reserve(HEAVY, 1, 0.0)
    ledger.observe(_snap(3.0), 20.0)
    before = ledger.outstanding_bytes()
    for key in range(10, 16):  # records admitted after the reading land in 1 s: the lead meter now says "short"
        ledger.reserve(HEAVY, key, 20.0)
        ledger.settle(HEAVY, key, 21.0)
        ledger.settle(HEAVY, key, 21.0, released=True)  # and leave: only the older record is open
    assert ledger.outstanding_bytes() == before  # its charge is what the last reading set
    ledger.observe(_snap(3.0), 25.0)  # the next reading applies the new horizon
    assert ledger._saved_horizons[HEAVY] < HORIZON


def test_an_admission_check_after_the_hold_expired_does_not_change_what_the_next_reading_restores() -> None:
    def run(*, check: bool) -> int | None:
        ledger = _ledger(first=5.0)
        _with_a_record_ever(ledger)
        ledger.observe(_snap(2.0), 10.0)  # another process frees 3 GiB: held, and taken off the base
        base = ledger._base
        assert base is not None and ledger._holds_bytes(10.0) > 0
        late = 10.0 + RELIEF_HOLD_SECONDS + 5.0
        if check:
            ledger.admits(HEAVY, late)
        ledger.observe(_snap(5.0), late)  # it comes back after the hold
        return ledger._base

    assert run(check=True) == run(check=False)
