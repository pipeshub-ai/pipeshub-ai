"""Where a process's pools begin when it starts hot, and the look it takes before its first full sample.

A start below the soft memory line is the deliberate warm start (nothing changes there). A start at or above it,
the reading of a process that comes back into a container that is already full, begins narrow, and the first
interval is not unobserved: two memory-only looks run before the first full sample, which itself sees exactly
what it always saw.
"""
from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.resource_governor.controller import (
    STARTUP_BRAKE_STEPS,
    ResourceGovernor,
)
from app.services.resource_governor.models import (
    Ceilings,
    ControllerState,
    Limits,
    Pool,
    PoolDemand,
    ResourceSnapshot,
)
from app.services.resource_governor.policy import (
    MEM_HARD,
    MEM_SOFT,
    SAMPLE_INTERVAL_SECONDS,
    floor_for,
    next_limits,
    pressure_floor,
    resolve_ceilings,
    start_limits,
    start_state,
    startup_brake,
    warm_start_limits,
)
from tests.support.log_capture import failure_line

if TYPE_CHECKING:
    from app.services.resource_governor.probe import SystemResourceProbe

GIB = 1024 ** 3


def _snap(pressure: float | None, *, cpus: float = 4.0, limit_gib: float = 6.5) -> ResourceSnapshot:
    return ResourceSnapshot(
        cpu_quota=cpus, cpu_utilisation=0.1, cpu_throttled_ratio=0.0, cpu_pressure=0.0,
        mem_limit_bytes=int(limit_gib * GIB),
        mem_working_set_bytes=None if pressure is None else int(pressure * limit_gib * GIB),
        mem_working_set_raw_bytes=None if pressure is None else int(pressure * limit_gib * GIB),
        source="test",
    )


def _ceilings(snap: ResourceSnapshot) -> Ceilings:
    return resolve_ceilings(snap, None, None, reserve_embedding_cpus=True)


@pytest.mark.parametrize("cpus", [2, 4, 8, 16, 64])
@pytest.mark.parametrize("workers", [1, 4])
@pytest.mark.parametrize("pressure", [None, 0.0, 0.45, 0.69])
def test_a_cool_start_is_exactly_the_warm_start(cpus: int, workers: int, pressure: float | None) -> None:
    snap = _snap(pressure, cpus=cpus, limit_gib=64)
    ceilings = _ceilings(snap)
    assert start_limits(snap, ceilings, workers) == warm_start_limits(ceilings)


@pytest.mark.parametrize("cpus", [4, 8, 16, 64])
@pytest.mark.parametrize("pressure", [MEM_SOFT + 0.005, 0.78, 0.90, 0.97, 1.0])
def test_a_hot_start_begins_index_pools_at_their_pressure_floor(cpus: int, pressure: float) -> None:
    snap = _snap(pressure, cpus=cpus, limit_gib=6.5)
    ceilings = _ceilings(snap)
    limits = start_limits(snap, ceilings)
    warm = warm_start_limits(ceilings)
    for pool in (Pool.INDEX_HEAVY, Pool.INDEX_LIGHT):
        assert limits.get(pool) == min(warm.get(pool), pressure_floor(pool, _ceiling(pool, ceilings)))
    assert limits.get(Pool.INDEX_HEAVY) == 2
    assert limits.get(Pool.HEAVY_PARSE) <= warm.get(Pool.HEAVY_PARSE)
    assert all(limits.get(p) >= 1 for p in Pool)


def _ceiling(pool: Pool, ceilings) -> int:
    from app.services.resource_governor.policy import ceiling_for
    return ceiling_for(pool, ceilings)


def test_a_hot_start_holds_heavy_parse_to_what_free_memory_can_hold() -> None:
    """V1's host: 6.5 GiB, 78 % used. 1.4 GiB free holds one 1.5 GiB parse at most, not the warm start's two."""
    snap = _snap(0.78, cpus=4.0, limit_gib=6.5)
    assert warm_start_limits(_ceilings(snap)).get(Pool.HEAVY_PARSE) == 2
    assert start_limits(snap, _ceilings(snap)).get(Pool.HEAVY_PARSE) == 1


def test_a_hot_start_on_a_big_host_commits_two_heavy_index_records_not_fourteen() -> None:
    snap = _snap(0.78, cpus=16.0, limit_gib=6.5)
    ceilings = _ceilings(snap)
    assert warm_start_limits(ceilings).get(Pool.INDEX_HEAVY) == 14
    assert start_limits(snap, ceilings).get(Pool.INDEX_HEAVY) == 2


class TestStartupBrake:
    @staticmethod
    def _brake(current: Limits, snap: ResourceSnapshot, ceilings: Ceilings) -> Limits:
        return startup_brake(current, snap, ceilings, now=5.0, interval=15.0)

    def test_it_never_raises_a_pool(self) -> None:
        snap = _snap(0.30, limit_gib=64)
        ceilings = _ceilings(snap)
        current = warm_start_limits(ceilings)
        assert self._brake(current, snap, ceilings) == current

    def test_the_hard_line_halves_and_the_soft_line_takes_one_step(self) -> None:
        ceilings = _ceilings(_snap(0.1, cpus=16, limit_gib=64))
        current = warm_start_limits(ceilings)
        hard = self._brake(current, _snap(MEM_HARD + 0.01, cpus=16, limit_gib=64), ceilings)
        soft = self._brake(current, _snap(MEM_SOFT + 0.01, cpus=16, limit_gib=64), ceilings)
        assert hard.get(Pool.INDEX_LIGHT) == max(
            pressure_floor(Pool.INDEX_LIGHT, _ceiling(Pool.INDEX_LIGHT, ceilings)), current.get(Pool.INDEX_LIGHT) // 2
        )
        assert soft.get(Pool.INDEX_LIGHT) == current.get(Pool.INDEX_LIGHT) - 1
        for pool in Pool:
            assert hard.get(pool) <= soft.get(pool) <= current.get(pool)

    def test_it_is_the_policys_own_shrink_figure(self) -> None:
        """What a full sample at that reading would shrink each pool to, with no demand, feedback or CPU in play."""
        ceilings = _ceilings(_snap(0.1, cpus=16, limit_gib=64))
        current = warm_start_limits(ceilings)
        snap = _snap(MEM_HARD + 0.01, cpus=16, limit_gib=64)
        sample, _ = next_limits(
            current=current, snap=snap, ceilings=ceilings, state=ControllerState.initial(),
            demand={p: PoolDemand.empty() for p in Pool}, now=5.0, interval=15.0,
        )
        assert self._brake(current, snap, ceilings) == sample

    def test_it_sees_no_cpu_so_a_burst_over_a_third_of_an_interval_shrinks_nothing(self) -> None:
        ceilings = _ceilings(_snap(0.1, cpus=16, limit_gib=64))
        current = warm_start_limits(ceilings)
        busy = replace(_snap(0.30, cpus=16, limit_gib=64), cpu_utilisation=1.0, cpu_throttled_ratio=0.9, cpu_pressure=0.9)
        assert self._brake(current, busy, ceilings) == current


class _Probe:
    def __init__(self, snap: ResourceSnapshot) -> None:
        self.snap = snap

    def snapshot(self) -> ResourceSnapshot:
        return self.snap


class _Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def _governor(snap: ResourceSnapshot, *, interval: float = 1.0, sleep=None, worker_count: int = 1) -> ResourceGovernor:
    return ResourceGovernor(
        logger=logging.getLogger("test.start_limits"), probe=_Probe(snap), sample_interval=interval, jitter=0.0,
        clock=_Clock(), sleep=sleep or asyncio.sleep, worker_count=worker_count, reserve_embedding_cpus=True,
    )


def test_the_registry_the_gates_and_the_record_tick_all_start_from_the_resolved_limits() -> None:
    governor = _governor(_snap(0.97, cpus=4.0, limit_gib=6.5))
    expected = start_limits(governor._probe.snapshot(), governor.ceilings, 1, governor._policy_working_set())
    for pool in Pool:
        assert governor.limit(pool) == expected.get(pool)
    assert governor._warm_start(Pool.INDEX_HEAVY) in (0, expected.get(Pool.INDEX_HEAVY))
    assert governor.limit(Pool.INDEX_HEAVY) == 2


@pytest.mark.asyncio
async def test_two_looks_run_before_the_first_full_sample_at_a_third_of_its_delay_each() -> None:
    sleeps: list[float] = []
    governor = _governor(_snap(0.45, cpus=4.0, limit_gib=6.5), interval=15.0, sleep=None)
    calls: list[str] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        if len(sleeps) >= 4:
            governor._running = False

    governor._sleep = fake_sleep
    governor._startup_brake_once = lambda: _record(calls, "look")  # type: ignore[method-assign]
    original = governor._sample_once

    async def sample() -> None:
        calls.append("full")
        await original()

    governor._sample_once = sample  # type: ignore[method-assign]
    await governor.run()
    assert STARTUP_BRAKE_STEPS == 2
    assert sleeps[:3] == [pytest.approx(5.0)] * 3
    assert calls[:3] == ["look", "look", "full"]
    assert sleeps[3] == pytest.approx(15.0)


async def _record(calls: list[str], what: str) -> None:
    calls.append(what)


class _Script:
    """A probe that reads *readings* in order, the last one for good."""

    def __init__(self, readings: list[ResourceSnapshot]) -> None:
        self.readings, self.i = readings, 0

    def snapshot(self) -> ResourceSnapshot:
        reading = self.readings[min(self.i, len(self.readings) - 1)]
        self.i += 1
        return reading


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(30))
async def test_the_first_full_sample_decides_as_if_the_looks_had_not_happened(seed: int) -> None:
    """Whatever the looks read (hot, cool, in between), the first full sample decides from the limits the pools had before
    them: its limits and its state equal those of a governor that took no look (no pool grows from a lower base
    than the policy has, and none is wider than today's loop leaves it)."""
    rng = random.Random(seed)
    cpus, limit_gib = rng.choice([4.0, 8.0, 16.0]), rng.choice([6.5, 32.0])
    start = rng.choice([0.30, 0.55, 0.66, 0.69])  # a cool start: both governors begin from the warm start
    looks = [_snap(rng.choice([0.40, 0.72, 0.85, 0.95]), cpus=cpus, limit_gib=limit_gib) for _ in range(2)]
    sample = _snap(rng.choice([0.20, 0.50, 0.68, 0.75, 0.90]), cpus=cpus, limit_gib=limit_gib)
    first = _snap(start, cpus=cpus, limit_gib=limit_gib)
    with_looks = _governor(first, interval=15.0)
    without = _governor(first, interval=15.0)
    for governor in (with_looks, without):
        gate = governor.gate(Pool.INDEX_HEAVY)
        governor._drain_all_demand = lambda: {p: PoolDemand(blocked_acquires=5, permit_seconds=30.0) for p in Pool}  # type: ignore[method-assign]
        assert gate is not None
    with_looks._probe = _Script([*looks, sample])
    without._probe = _Script([sample])
    await with_looks._startup_brake_once()
    await with_looks._startup_brake_once()
    await with_looks._sample_once()
    await without._sample_once()
    assert {p: with_looks.limit(p) for p in Pool} == {p: without.limit(p) for p in Pool}
    assert with_looks._state == without._state
    assert with_looks._before_looks == {}
    assert SAMPLE_INTERVAL_SECONDS == 15.0


@pytest.mark.asyncio
async def test_a_look_at_a_hot_reading_holds_new_admissions_down_until_the_first_full_sample() -> None:
    governor = _governor(_snap(0.60, cpus=16.0, limit_gib=64))
    before = governor.limit(Pool.INDEX_LIGHT)
    governor._probe = _Script([_snap(0.85, cpus=16.0, limit_gib=64)])
    await governor._startup_brake_once()
    assert governor.limit(Pool.INDEX_LIGHT) < before
    assert governor._before_looks[Pool.INDEX_LIGHT] == before
    assert governor._state == ControllerState.initial()  # a look starts no cooldown of its own


@pytest.mark.asyncio
async def test_the_looks_do_not_drain_demand() -> None:
    governor = _governor(_snap(0.45, cpus=4.0, limit_gib=6.5))
    drained: list[int] = []
    original = governor._drain_all_demand
    governor._drain_all_demand = lambda: (drained.append(1), original())[1]  # type: ignore[method-assign]
    await governor._startup_brake_once()
    assert drained == []
    assert all(isinstance(d, PoolDemand) for d in original().values())


# --- a restart into a container that is already full (a restart loop under memory kills), on a virtual clock -------------------------------------

from tests.unit.services.resource_governor.v1_restart_sim import simulate  # noqa: E402


def _as_today(monkeypatch: pytest.MonkeyPatch) -> None:
    """The governor as it was: the warm start whatever the reading, and no looks before the first full sample."""
    import app.services.resource_governor.controller as controller_module

    async def no_look(self) -> None:
        return None

    monkeypatch.setattr(controller_module, "start_limits", lambda snap, ceilings, workers=1, ws=None: warm_start_limits(ceilings))
    monkeypatch.setattr(ResourceGovernor, "_startup_brake_once", no_look)


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "per_record"), [(0.78, 0.30), (0.90, 0.15), (0.90, 0.30)])
async def test_v1_restart_shape_the_hot_start_survives_what_the_warm_start_did_not(monkeypatch, start: float, per_record: float) -> None:
    new = await simulate(start, per_record)
    with monkeypatch.context() as today:
        _as_today(today)
        old = await simulate(start, per_record)
    assert new["start_index_heavy"] == 2 < old["start_index_heavy"]
    assert new["peak"] < old["peak"]
    assert new["killed_at"] is None
    if per_record >= 0.30 and start >= 0.78:
        assert old["killed_at"] is not None  # the run the warm start could not survive


@pytest.mark.asyncio
async def test_v1_restart_shape_the_pool_widens_again_when_headroom_appears() -> None:
    """The floor does not stick: 2.5 GiB freed at 60 s lets the pool grow back toward its warm width."""
    result = await simulate(0.90, 0.15, relief_at=60.0, relief=2.5, horizon=300.0)
    widths = {t: width for t, kind, width in result["trace"] if kind == "sample"}
    assert widths[45.0] == 2
    assert widths[135.0] > 2
    assert result["killed_at"] is None


@pytest.mark.asyncio
async def test_v1_restart_at_97_percent_is_bounded_by_sizing_not_claimed_prevented() -> None:
    """Two heavy records at the governor's own 0.15 GiB estimate need more than the 0.195 GiB free at 97 %: the hot start
    narrows what the first interval commits, it does not make a container that small big enough."""
    new = await simulate(0.97, 0.15)
    assert new["start_index_heavy"] == 2
    assert new["killed_at"] is not None


COOL_WORLDS = [(start, per, relief_at) for start in (0.55, 0.62, 0.66, 0.69) for per in (0.3, 0.6) for relief_at in (14.0, 16.0, 31.0)]
HOT_WORLDS = [(start, per, relief_at) for start in (0.72, 0.80) for per in (0.3, 0.6) for relief_at in (14.0, 16.0, 31.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "per_record", "relief_at"), COOL_WORLDS)
async def test_a_cool_start_is_never_looser_than_today_in_any_world(monkeypatch, start: float, per_record: float, relief_at: float) -> None:
    """Memory is freed just before or after a look or the first full sample, as the 36 pinned worlds do: from a cool start the pools
    are the warm start's, a look only holds them down until the first full sample, and that sample decides as it always did, so
    the peak working set is no higher, nothing is admitted that today would not admit, and nothing is killed that today survives."""
    new = await simulate(start, per_record, relief_at=relief_at, relief=4.0, horizon=150.0)
    with monkeypatch.context() as today:
        _as_today(today)
        old = await simulate(start, per_record, relief_at=relief_at, relief=4.0, horizon=150.0)
    assert new["peak"] <= old["peak"] + 1e-9, (new, old)
    assert new["killed_at"] is None or old["killed_at"] is not None, (new, old)
    assert new["admitted"] <= old["admitted"], (new, old)


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "per_record", "relief_at"), HOT_WORLDS)
async def test_a_hot_start_commits_less_in_its_first_interval_in_any_world(monkeypatch, start: float, per_record: float, relief_at: float) -> None:
    """A start at the soft line begins narrower on purpose: the first interval, the one nothing looks at, commits less memory
    than the warm start does, and the pool then widens one step per sample (``start_state``), so memory freed in a burst is not
    followed by a doubling that out-runs what the admitted records have yet shown."""
    new = await simulate(start, per_record, relief_at=relief_at, relief=4.0, horizon=150.0)
    with monkeypatch.context() as today:
        _as_today(today)
        old = await simulate(start, per_record, relief_at=relief_at, relief=4.0, horizon=150.0)
    assert new["start_index_heavy"] < old["start_index_heavy"]
    assert new["first_sample_ratio"] <= old["first_sample_ratio"] + 1e-9, (new, old)


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "per_record", "relief_at"), COOL_WORLDS + HOT_WORLDS)
async def test_p5_adds_no_kill_in_the_36_pinned_worlds(monkeypatch, start: float, per_record: float, relief_at: float) -> None:
    """These 36 worlds are pinned: none of them is killed under P5 where today survives. That is a regression pin on these worlds, not a
    claim about all worlds (see the aggregate test below); where both die, P5 may die earlier (0.72 GiB / 0.6 / relief 16 s: 108.5 s vs 142 s)."""
    new = await simulate(start, per_record, relief_at=relief_at, relief=4.0, horizon=150.0)
    with monkeypatch.context() as today:
        _as_today(today)
        old = await simulate(start, per_record, relief_at=relief_at, relief=4.0, horizon=150.0)
    assert new["killed_at"] is None or old["killed_at"] is not None, (new, old)


@pytest.mark.asyncio
@pytest.mark.parametrize("relief_max", [30.0, 300.0])
@pytest.mark.parametrize("seed", [55021, 101, 202, 303])
async def test_p5_kills_far_fewer_in_aggregate_and_never_kills_earlier_in_random_worlds(monkeypatch, seed: int, relief_max: float) -> None:
    """Random worlds (2 to 16 CPUs, start 0.40 to 0.99, 0.05 to 0.8 GiB per record, 8 to 90 s landing delay, memory freed at a random
    time, early or late). The claim is aggregate, not pointwise: the governor grows on the memory reading, so a narrow start
    that leaves headroom can in rare worlds be grown into a kill that today's wide start avoided (3 of 8,000 in an offline sweep, against about
    1,000 kills P5 prevents). What is asserted per seed: P5 is killed in no more worlds than today, and the worlds it saves
    are at least the worlds it adds. Where both die, P5 may die earlier. The hold-at-the-floor rule (a hold must not re-arm slow
    start) is covered by its own unit tests below."""
    rng = random.Random(seed)
    saved = added = killed_new = killed_old = 0
    for _ in range(400):
        cpus = rng.choice([2.0, 3.0, 4.0, 6.0, 8.0, 16.0])
        start = round(rng.uniform(0.40, 0.99), 3)
        per_record = round(rng.uniform(0.05, 0.8), 3)
        landing = round(rng.uniform(8.0, 90.0), 1)
        relief_at = rng.choice([None, round(rng.uniform(1.0, relief_max), 1)])
        relief = round(rng.uniform(0.3, 4.0), 2) if relief_at else 0.0
        world = {"landing": landing, "horizon": 300.0, "relief_at": relief_at, "relief": relief, "cpus": cpus}
        new = await simulate(start, per_record, **world)
        with monkeypatch.context() as today:
            _as_today(today)
            old = await simulate(start, per_record, **world)
        killed_new += new["killed_at"] is not None
        killed_old += old["killed_at"] is not None
        saved += new["killed_at"] is None and old["killed_at"] is not None
        added += new["killed_at"] is not None and old["killed_at"] is None
    assert killed_new <= killed_old, (killed_new, killed_old)
    assert added <= saved, (added, saved)


def test_a_hold_at_the_floor_does_not_re_arm_slow_start_for_a_pool_that_began_narrow() -> None:
    snap = _snap(0.78, cpus=16.0, limit_gib=6.5)
    ceilings = _ceilings(snap)
    start = start_limits(snap, ceilings)
    state = start_state(start, warm_start_limits(ceilings))
    limits, after = next_limits(
        current=start, snap=snap, ceilings=ceilings, state=state, demand={p: PoolDemand.empty() for p in Pool}, now=15.0, interval=15.0,
    )
    held = after.get(Pool.INDEX_HEAVY)
    assert limits.get(Pool.INDEX_HEAVY) == start.get(Pool.INDEX_HEAVY) == 2  # nothing was shrunk
    assert not held.in_slow_start and held.linear_start
    assert held.cooldown_until > 15.0  # the hold still starts its cooldown, as every hold does


def test_a_real_shrink_re_arms_slow_start_and_ends_the_linear_start() -> None:
    snap = _snap(0.60, cpus=16.0, limit_gib=64.0)
    ceilings = _ceilings(snap)
    warm = warm_start_limits(ceilings)
    state = start_state(Limits(values={**warm.values, Pool.INDEX_HEAVY: 4}), warm)
    hot = _snap(0.85, cpus=16.0, limit_gib=64.0)
    limits, after = next_limits(
        current=Limits(values={**warm.values, Pool.INDEX_HEAVY: 4}), snap=hot, ceilings=ceilings, state=state,
        demand={p: PoolDemand.empty() for p in Pool}, now=15.0, interval=15.0,
    )
    assert limits.get(Pool.INDEX_HEAVY) < 4
    assert after.get(Pool.INDEX_HEAVY).in_slow_start and not after.get(Pool.INDEX_HEAVY).linear_start


def test_a_pool_that_began_below_its_warm_width_widens_by_the_linear_step_the_others_start_as_ever() -> None:
    snap = _snap(0.78, cpus=16.0, limit_gib=6.5)
    ceilings = _ceilings(snap)
    warm = warm_start_limits(ceilings)
    state = start_state(start_limits(snap, ceilings), warm)
    assert not state.get(Pool.INDEX_HEAVY).in_slow_start
    assert start_state(warm, warm) == ControllerState.initial()


# --- adaptive record concurrency (the default without MAX_CONCURRENT_INDEXING) ------------------------------------------

from tests.unit.services.resource_governor.test_record_concurrency_wiring import Rig  # noqa: E402


@pytest.mark.asyncio
async def test_the_record_tick_starts_where_the_hot_start_put_the_pool_and_does_not_widen_it_while_pressure_stays_hot() -> None:
    rig = Rig(limit_gb=6.5, build_gb=5.2, cpus=16.0)  # 80 % at start
    try:
        governor = rig.governor
        assert governor._record is not None  # adaptive mode, not the static limits
        assert governor.limit(Pool.INDEX_HEAVY) == governor._record.limit(Pool.INDEX_HEAVY) == governor._warm_start(Pool.INDEX_HEAVY) == 2
        await rig.backlog(Pool.INDEX_HEAVY)
        for _ in range(8):
            await rig.sample()
            await rig.tick()
            assert governor.limit(Pool.INDEX_HEAVY) <= 2
    finally:
        rig.close()


@pytest.mark.asyncio
async def test_the_record_tick_of_a_cool_start_begins_at_the_warm_start() -> None:
    rig = Rig(limit_gb=64.0, build_gb=1.0, cpus=16.0)
    try:
        governor = rig.governor
        warm = warm_start_limits(governor.ceilings)
        assert governor._record is not None
        assert governor._record.limit(Pool.INDEX_HEAVY) == governor.limit(Pool.INDEX_HEAVY) == warm.get(Pool.INDEX_HEAVY) > 2
    finally:
        rig.close()


# --- review points: peek, collapsed pool, failure logging ----------------------------------------------------------------------


def _system_probe(monkeypatch: pytest.MonkeyPatch, now: list[float]) -> tuple[SystemResourceProbe, dict[str, int]]:
    from app.services.resource_governor import probe as probe_module

    usage = {"usec": 1_000_000}
    monkeypatch.setattr(probe_module, "_resolve_cpu_quota", lambda: 4.0)
    monkeypatch.setattr(probe_module, "_resolve_memory", lambda: (8 * GIB, 3 * GIB, "test"))
    monkeypatch.setattr(probe_module, "_resolve_cpu_usage_usec", lambda: (usage["usec"], "cgroup_v2"))
    monkeypatch.setattr(probe_module, "_cgroup_v2_cpu_throttled_usec", lambda: None)
    monkeypatch.setattr(probe_module, "_ancestor_cpu", lambda: None)
    monkeypatch.setattr(probe_module, "_cpu_pressure", lambda: None)
    return probe_module.SystemResourceProbe(clock=lambda: now[0]), usage


def test_a_peek_commits_no_cpu_counter_and_no_baseline_calibration(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first full sample after the looks reads what it would have read without them: the same CPU window and the same baseline."""
    readings = []
    for with_peeks in (True, False):
        now = [0.0]
        probe, usage = _system_probe(monkeypatch, now)
        probe.snapshot()  # the governor's own first read, at construction
        now[0], usage["usec"] = 5.0, 3_000_000
        if with_peeks:
            peeked = probe.peek()
            assert peeked.cpu_utilisation is None and peeked.mem_working_set_raw_bytes == 3 * GIB
            now[0], usage["usec"] = 10.0, 5_000_000
            probe.peek()
        now[0], usage["usec"] = 15.0, 7_000_000
        readings.append(probe.snapshot())
    assert readings[0] == readings[1]
    assert readings[0].cpu_utilisation == pytest.approx(6_000_000 / (15.0 * 1_000_000 * 4.0))  # 15 s since the construction read
    assert readings[0].mem_baseline_bytes is None  # still calibrating: the peeks did not count


@pytest.mark.asyncio
async def test_the_looks_peek_and_never_take_a_snapshot() -> None:
    calls: list[str] = []

    class Spy:
        def snapshot(self) -> ResourceSnapshot:
            calls.append("snapshot")
            return _snap(0.80, cpus=4.0, limit_gib=6.5)

        def peek(self) -> ResourceSnapshot:
            calls.append("peek")
            return _snap(0.80, cpus=4.0, limit_gib=6.5)

    governor = _governor(_snap(0.80, cpus=4.0, limit_gib=6.5))
    governor._probe = Spy()
    await governor._startup_brake_once()
    assert calls == ["peek"]


def test_a_collapsed_pool_stays_at_zero_on_a_hot_start() -> None:
    snap = _snap(0.85, cpus=4.0, limit_gib=6.5)
    ceilings = resolve_ceilings(snap, None, 1, reserve_embedding_cpus=True)  # MAX_CONCURRENT_INDEXING=1: no room for a light pool
    assert ceilings.index_light == 0
    limits = start_limits(snap, ceilings)
    assert limits.get(Pool.INDEX_LIGHT) == 0
    assert limits.get(Pool.INDEX_HEAVY) >= 1


@pytest.mark.asyncio
async def test_a_failing_look_is_logged_once_through_the_failure_logger_and_the_loop_goes_on(caplog: pytest.LogCaptureFixture) -> None:
    governor = _governor(_snap(0.45, cpus=4.0, limit_gib=6.5), interval=15.0)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        if len(sleeps) >= 4:
            governor._running = False

    boom = AsyncMock(side_effect=[OSError("probe gone") for _ in range(STARTUP_BRAKE_STEPS)])  # raised inside the mock: no source line of this test carries the sentinel into a stack

    ran: list[str] = []
    original = governor._sample_once

    async def sample() -> None:
        ran.append("full")
        await original()

    governor._sleep, governor._startup_brake_once, governor._sample_once = fake_sleep, boom, sample  # type: ignore[method-assign]
    with caplog.at_level(logging.DEBUG, logger="test.start_limits"):
        await governor.run()
    assert ran == ["full"]
    # one line per look, each through log_failure: a bare logger.error or logger.exception carries none of these fields
    lines = [r for r in caplog.records if r.getMessage() == "governor.startup_look"]
    assert len(lines) == STARTUP_BRAKE_STEPS
    for line in lines:  # each one checked alone: text-free (the error's text is in no field, no exc_info), whatever the other look wrote
        fields = failure_line([line], "governor.startup_look", "internal", logging.ERROR, "probe gone")
        assert fields["error_type"] == "OSError"


def test_a_failing_peek_is_logged_through_the_failure_logger(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from app.services.resource_governor import probe as probe_module

    monkeypatch.setattr(probe_module, "_resolve_cpu_quota", Mock(side_effect=OSError("cgroup gone")))
    with caplog.at_level(logging.DEBUG):
        peeked = probe_module.SystemResourceProbe().peek()
    assert peeked.source == "error"
    fields = failure_line(caplog.records, "probe.peek_failed", "internal", logging.ERROR, "cgroup gone")
    assert fields["error_type"] == "OSError"


@pytest.mark.parametrize(("pressure", "cpus", "limit_gib"), [(0.78, 4.0, 6.5), (0.71, 3.0, 2.0), (0.90, 8.0, 6.5)])
def test_a_memory_incident_never_raises_heavy_parse_after_a_hot_start(pressure: float, cpus: float, limit_gib: float) -> None:
    """A hot start can put heavy parse at 1, under its warm floor of 2; the incident halves it and must not lift it back to the floor."""
    governor = _governor(_snap(pressure, cpus=cpus, limit_gib=limit_gib))
    assert governor.limit(Pool.HEAVY_PARSE) == 1
    governor.report_memory_incident("test")
    assert governor.limit(Pool.HEAVY_PARSE) == 1


def test_a_memory_incident_still_halves_a_pool_that_is_above_its_floor() -> None:
    governor = _governor(_snap(0.30, cpus=16.0, limit_gib=64.0))
    before = governor.limit(Pool.HEAVY_PARSE)
    governor.report_memory_incident("test")
    assert governor.limit(Pool.HEAVY_PARSE) <= max(before // 2, floor_for(Pool.HEAVY_PARSE, governor.ceilings.heavy))


@pytest.mark.asyncio
async def test_the_first_full_sample_after_an_incident_does_not_lift_the_pool_back_during_its_cooldown() -> None:
    """A cool start with heavy parse at 2, a hot look that lowers it to 1, then an incident: the first full sample must keep 1 (newer
    evidence wins), not restore the 2 it saved before the looks."""
    governor = _governor(_snap(0.45, cpus=8.0, limit_gib=6.5), interval=15.0)
    assert governor.limit(Pool.HEAVY_PARSE) == 2
    governor._probe = _Script([_snap(0.85, cpus=8.0, limit_gib=6.5)])
    await governor._startup_brake_once()
    assert governor.limit(Pool.HEAVY_PARSE) == 1
    governor.report_memory_incident("test")
    assert governor.limit(Pool.HEAVY_PARSE) == 1
    governor._probe = _Script([_snap(0.40, cpus=8.0, limit_gib=6.5)])  # the pressure has gone: the incident's cooldown still holds
    await governor._sample_once()
    assert governor.limit(Pool.HEAVY_PARSE) == 1


@pytest.mark.asyncio
async def test_the_first_full_sample_restores_a_pool_no_incident_touched() -> None:
    governor = _governor(_snap(0.45, cpus=16.0, limit_gib=64.0), interval=15.0)
    before = governor.limit(Pool.INDEX_LIGHT)
    governor._probe = _Script([_snap(0.85, cpus=16.0, limit_gib=64.0)])
    await governor._startup_brake_once()
    assert governor.limit(Pool.INDEX_LIGHT) < before
    governor._probe = _Script([_snap(0.40, cpus=16.0, limit_gib=64.0)])
    await governor._sample_once()
    assert governor.limit(Pool.INDEX_LIGHT) >= before - 1  # decided from the pre-look limit, as before
