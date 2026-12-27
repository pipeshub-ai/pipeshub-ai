"""A throttle under the auto profile (a real ``ContainerLink`` on a ledger) is answered once and the answer is not undone."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.capacity import runtime
from app.services.resource_governor.models import Ceilings, Limits, Pool
from tests.unit.capacity.test_governor_auto import _link_with_shared

from .test_record_concurrency_wiring import (  # noqa: F401
    LIGHT,
    FakeKeys,
    _policy_sample,
    _throttled,
    _warm,
    rig_factory,
)

if TYPE_CHECKING:
    from app.services.resource_governor.container_link import ContainerLink


def _real_container(rig, tmp_path) -> ContainerLink:
    c = rig.governor._ceilings
    shared = Limits(values={p: rig.limit(p) for p in Pool})
    return _link_with_shared(tmp_path, shared, fleet=Ceilings(c.heavy, c.light, c.index_heavy, c.index_light))


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True], ids=["owned", "deferred"])
async def test_a_throttle_cut_by_the_tick_survives_the_next_shared_step(rig_factory, tmp_path, deferred) -> None:  # noqa: F811
    runtime.reset_for_tests()
    keys = FakeKeys()
    rig = rig_factory(keys=keys)
    await _warm(rig)
    if deferred:
        keys.present = False  # a missing signal: the policy (here: the container step) raises this pool
    await rig.tick()
    rig.governor._container = _real_container(rig, tmp_path)
    start = rig.limit(LIGHT)
    await _throttled(rig)
    await rig.tick()
    cut = rig.limit(LIGHT)
    assert cut < start, "the tick cut on the throttle"
    for _ in range(3):
        await _policy_sample(rig)
        assert rig.limit(LIGHT) <= cut + 1, f"{'deferred' if deferred else 'owned'} pool: cut {start}->{cut} undone to {rig.limit(LIGHT)} by the shared step"
    runtime.reset_for_tests()


@pytest.mark.asyncio
async def test_after_a_fall_back_the_local_halving_is_not_undone_when_its_cooldown_ends(rig_factory, tmp_path) -> None:  # noqa: F811
    runtime.reset_for_tests()
    rig = rig_factory()
    await _warm(rig)
    for _ in range(3):
        rig.governor._record.tick_failed()
    assert rig.governor.record_mode == "static"
    rig.governor._container = _real_container(rig, tmp_path)
    start = rig.limit(LIGHT)
    await _throttled(rig)
    await _policy_sample(rig)
    halved = rig.limit(LIGHT)
    assert halved < start, "the local policy answers after the fall back"
    seen = []
    for _ in range(6):  # 90 s: past the 60 s incident cooldown
        await _policy_sample(rig)
        seen.append(rig.limit(LIGHT))
    assert max(seen) <= halved + 3, f"halved {start}->{halved}, then {seen}: snapped back to the shared limit"
    runtime.reset_for_tests()


@pytest.mark.asyncio
async def test_in_static_mode_the_shared_ramp_halves_and_regrows_gradually(rig_factory, tmp_path) -> None:  # noqa: F811
    runtime.reset_for_tests()
    rig = rig_factory(adaptive=False)
    await rig.sample()
    rig.governor._container = _real_container(rig, tmp_path)
    start = rig.limit(LIGHT)
    await _throttled(rig)
    await _policy_sample(rig)
    halved = rig.limit(LIGHT)
    seen = []
    for _ in range(6):
        await _policy_sample(rig)
        seen.append(rig.limit(LIGHT))
    assert halved < start and max(seen) <= halved + 3, (start, halved, seen)
    runtime.reset_for_tests()


@pytest.mark.asyncio
async def test_after_a_stale_reading_the_local_halving_is_not_undone_when_its_cooldown_ends(rig_factory, tmp_path) -> None:  # noqa: F811
    runtime.reset_for_tests()
    rig = rig_factory()
    await _warm(rig)
    await rig.tick()
    rig.governor._container = _real_container(rig, tmp_path)
    start = rig.limit(LIGHT)
    rig.clock.now += 40.0
    await rig.governor.record_tick()  # stale: the policy answers throttles
    await _throttled(rig)
    await rig.sample()
    halved = rig.limit(LIGHT)
    seen = []
    for _ in range(6):
        rig.clock.now += 15.0
        await rig.sample()  # the tick stays stale (no record_tick): the policy is the raiser
        seen.append(rig.limit(LIGHT))
    assert halved < start and max(seen) <= halved + 3, (start, halved, seen)
    runtime.reset_for_tests()
