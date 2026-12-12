"""Edge cases of the record-concurrency wiring: what the tick keeps of a failed step, what it owes the memory reader, how it shares
the auto profile's limit and how a fallen-back process answers throttles. Each test fails without the change it pins."""
from __future__ import annotations

import pytest

from app.capacity import runtime
from app.services.llm_gateway.embed_window import Headroom, KeyReading, KeysReading
from app.services.resource_governor.models import Limits, Pool
from app.services.resource_governor.record_concurrency import key_verdict

from .test_record_concurrency_container import _real_container
from .test_record_concurrency_wiring import (  # noqa: F401
    HEAVY,
    LIGHT,
    FakeKeys,
    _policy_sample,
    _throttled,
    _warm,
    rig_factory,
)


def _headroom(*, admissions: int, waiting: int = 0, share: float | None = 0.3) -> Headroom:
    return Headroom(
        share=share, tpm_share=share, rpm_share=None, slot_wait_s=0.0, slot_waits=0, byte_wait_s=0.0, byte_waits=0, bucket_wait_s=0.0,
        bucket_waits=0, waiting_batches=waiting, admissions=admissions, zero_wait_admissions=admissions, window=8, in_use=1,
    )


class _TwoKeys:
    """An idle key this process once used, and a key with records on it."""

    def __init__(self) -> None:
        self.step = 0

    def admit(self, n: int, *, zero_wait: int) -> None:
        pass

    def snapshot(self) -> KeysReading:
        self.step += 1
        return KeysReading((
            KeyReading("old", _headroom(admissions=5), 0, True),
            KeyReading("live", _headroom(admissions=10 * self.step), 2, True),
        ))


@pytest.mark.asyncio
async def test_a_key_nothing_embeds_against_does_not_hold_the_pools_from_growing(rig_factory) -> None:  # noqa: F811
    rig = rig_factory(keys=_TwoKeys())
    await _warm(rig)
    await rig.tick()
    tick = rig.governor._record
    signals = tick._key_signals(rig.keys.snapshot(), tick._previous, {})
    assert len(signals) == 1, "the idle key has no signal of its own"
    assert key_verdict(signals[0], 0.5) in {"short", "bound", "window", "at_target"}


@pytest.mark.asyncio
async def test_a_throttle_the_tick_could_not_finish_stepping_is_left_to_the_policy(rig_factory) -> None:  # noqa: F811
    class FailsForLight:
        def observe(self, sample) -> None:
            pass

        def read(self, pool: Pool, unlanded: dict[Pool, int]) -> object:
            if pool is LIGHT:
                raise RuntimeError("memory reading failed")

    rig = rig_factory(memory=FailsForLight())
    await _warm_without_memory(rig)
    tick = rig.governor._record
    await _throttled(rig)
    before = dict(tick._previous.answered)
    with pytest.raises(RuntimeError):
        await rig.tick()
    assert tick.take_throttle_ownership() == frozenset(), "the pool stepped before the failure is not acknowledged"
    assert tick._previous.answered == before


async def _warm_without_memory(rig) -> None:
    """Samples and one tick that only takes baselines (the memory reader is not asked before a pool has a previous reading)."""
    await rig.sample()
    await rig.tick()


@pytest.mark.asyncio
async def test_the_policys_answer_before_the_first_tick_is_not_spent_on_a_later_throttle(rig_factory) -> None:  # noqa: F811
    rig = rig_factory()
    await rig.sample()
    await _throttled(rig)  # throttle A, drained and answered by this sample
    await _policy_sample(rig)
    assert rig.governor._record._previous.answered, "the policy's answer is a credit"
    await rig.tick()  # the first tick takes the baseline, which already holds A
    assert not any(rig.governor._record._previous.answered.values())
    told: list[int] = []
    controllers = rig.governor._record._controllers
    inner = controllers[LIGHT]

    class Spy:
        def __getattr__(self, name):  # noqa: ANN204
            return getattr(inner, name)

        def step(self, signals):  # noqa: ANN202
            told.append(signals.throttles)
            return inner.step(signals)

    controllers[LIGHT] = Spy()
    await _throttled(rig)  # throttle B
    await rig.tick()
    assert told[-1] == 1, "B is the tick's to answer, not the answer to A"


@pytest.mark.asyncio
async def test_records_admitted_since_the_last_memory_sample_stay_owed_on_every_tick(rig_factory) -> None:  # noqa: F811
    rig = rig_factory()
    await _warm(rig)
    asked: list[dict[Pool, int]] = []
    tick = rig.governor._record
    inner = tick._memory

    class Recording:
        def observe(self, sample) -> None:
            inner.observe(sample)

        def read(self, pool: Pool, unlanded: dict[Pool, int]) -> object:
            asked.append(dict(unlanded))
            return inner.read(pool, unlanded)

    tick._memory = Recording()
    await rig.backlog(HEAVY, 6, land=False)
    await rig.tick()
    first = max(a.get(HEAVY, 0) for a in asked)
    assert first > 0
    asked.clear()
    rig.clock.now += 2.0
    await rig.governor.record_tick()  # the same records are still there and no policy sample has seen them
    assert max(a.get(HEAVY, 0) for a in asked) >= first
    asked.clear()
    await rig.sample()  # a new policy sample accounts for them
    rig.clock.now += 2.0
    await rig.governor.record_tick()
    assert max(a.get(HEAVY, 0) for a in asked) < first


@pytest.mark.asyncio
async def test_the_first_pool_sized_in_a_tick_is_reserved_against_both_pools_new_records(rig_factory) -> None:  # noqa: F811
    """Each memory read reserves every index pool. Heavy is sized first, so heavy's read must already hold light's admissions of the same tick,
    or heavy can grow against a shared reserve that is short by light's in-flight records."""
    rig = rig_factory()
    await _warm(rig)
    asked: list[tuple[Pool, dict[Pool, int]]] = []
    tick = rig.governor._record
    inner = tick._memory

    class Recording:
        def observe(self, sample) -> None:
            inner.observe(sample)

        def read(self, pool: Pool, unlanded: dict[Pool, int]) -> object:
            asked.append((pool, dict(unlanded)))
            return inner.read(pool, unlanded)

    tick._memory = Recording()
    await rig.backlog(HEAVY, 4, land=False)
    await rig.backlog(LIGHT, 5, land=False)
    await rig.tick()
    by_pool = dict(asked)
    assert set(by_pool) == {HEAVY, LIGHT}
    assert by_pool[HEAVY].get(LIGHT, 0) > 0, "heavy's read was sized without light's records admitted this tick"
    assert by_pool[HEAVY] == by_pool[LIGHT], "every pool is read against the same owed map"


@pytest.mark.asyncio
async def test_a_raise_by_the_tick_stays_within_what_the_shared_ramp_allows(rig_factory, tmp_path) -> None:  # noqa: F811
    runtime.reset_for_tests()
    rig = rig_factory()
    await _warm(rig)
    container = _real_container(rig, tmp_path)
    rig.governor._container = container
    start = rig.limit(LIGHT)
    allowed = {"n": start}

    def step(**kw):  # noqa: ANN202
        limits, state = kw["own"]
        return Limits(values={**limits.values, LIGHT: allowed["n"], HEAVY: rig.limit(HEAVY)}), state

    container.step = step
    await rig.sample()  # the shared ramp gives this process `start` for the light pool
    await rig.backlog(LIGHT)
    for _ in range(2):  # inside the policy's reading: the tick raises, the shared limit holds it
        await rig.tick()
    assert rig.limit(LIGHT) == start, "a follower's tick does not lift the gate above the shared limit"
    allowed["n"] = start + 6
    await rig.sample()
    for _ in range(2):
        await rig.tick()
    assert start < rig.limit(LIGHT) <= start + 6
    runtime.reset_for_tests()


@pytest.mark.asyncio
async def test_a_fallen_back_process_still_gives_the_shared_ramp_its_throttles(rig_factory, tmp_path) -> None:  # noqa: F811
    runtime.reset_for_tests()
    rig = rig_factory()
    await _warm(rig)
    container = _real_container(rig, tmp_path)
    rig.governor._container = container
    sent: list[int] = []
    real = container.step

    def spy(**kw):  # noqa: ANN202
        sent.append(sum(kw["feedback"].throttles.values()))
        return real(**kw)

    container.step = spy
    await _throttled(rig)
    await _policy_sample(rig)
    assert sent and sent[-1] == 0, "while the tick answers throttles, the shared ramp does not"
    for _ in range(3):
        rig.governor._record.tick_failed()
    assert rig.governor.record_mode == "static"
    sent.clear()
    await _throttled(rig)
    await _policy_sample(rig)
    assert sent and sent[-1] > 0, "after the fall back the shared ramp answers them again"
    runtime.reset_for_tests()


@pytest.mark.asyncio
async def test_a_deferred_pool_recovers_one_record_at_a_time_on_the_shared_path_too(rig_factory, tmp_path) -> None:  # noqa: F811
    runtime.reset_for_tests()
    keys = FakeKeys()
    rig = rig_factory(keys=keys)
    await _warm(rig)
    container = _real_container(rig, tmp_path)
    rig.governor._container = container
    start = rig.limit(LIGHT)
    shared = {"n": None}

    def step(**kw):  # noqa: ANN202
        limits, state = kw["own"]
        n = limits.get(LIGHT) if shared["n"] is None else shared["n"]
        return Limits(values={**limits.values, LIGHT: n}), state

    container.step = step
    await _throttled(rig)
    await rig.tick()
    cut = rig.limit(LIGHT)
    assert cut < start
    keys.present = False  # a missing signal: once the cut's hold-off is over the pool is deferred to the policy
    for _ in range(8):
        await rig.tick()
    assert LIGHT not in rig.governor._record.owned, "the pool is deferred"
    cut = rig.limit(LIGHT)
    shared["n"] = start  # the shared ramp still allows the old limit
    for _ in range(3):
        await _policy_sample(rig)
        assert rig.limit(LIGHT) <= cut + 1, f"cut {start}->{cut}, then {rig.limit(LIGHT)}: the shared result jumped back"
        cut = rig.limit(LIGHT)
    runtime.reset_for_tests()


@pytest.mark.asyncio
async def test_a_memory_incident_survives_a_tick_that_fails_and_is_used_once(rig_factory) -> None:  # noqa: F811
    class FailsOnce:
        def __init__(self) -> None:
            self.fail = True

        def observe(self, sample) -> None:
            pass

        def read(self, pool: Pool, unlanded: dict[Pool, int]) -> object:
            if self.fail:
                raise RuntimeError("memory reading failed")
            return None

    memory = FailsOnce()
    rig = rig_factory(memory=memory)
    memory.fail = False
    await _warm(rig)
    memory.fail = True
    rig.governor.report_memory_incident("test")
    assert rig.governor._incident_pending is True
    with pytest.raises(RuntimeError):
        await rig.tick()
    assert rig.governor._incident_pending is True, "the incident is kept for the retry"
    memory.fail = False
    await rig.tick()
    assert rig.governor._incident_pending is False, "and used once"


@pytest.mark.asyncio
async def test_a_failed_record_tick_is_logged_with_the_failure_fields(rig_factory, caplog) -> None:  # noqa: F811
    rig = rig_factory()
    await _warm(rig)

    async def boom() -> None:
        raise RuntimeError("tick failed")

    async def one_round(_delay: float) -> None:
        rig.governor._running = False  # the loop ends after this round

    rig.governor.record_tick = boom
    rig.governor._sleep = one_round
    rig.governor._running = True
    with caplog.at_level("DEBUG"):
        await rig.governor._run_record_ticks()
    records = [r for r in caplog.records if getattr(r, "event_name", None) == "governor.record_tick_failed"]
    assert records, [r.getMessage() for r in caplog.records]
    assert records[0].outcome == "failure"
    assert records[0].error_class


@pytest.mark.asyncio
async def test_a_pool_held_back_in_downstream_recovery_can_still_be_raised_by_the_tick(rig_factory, tmp_path) -> None:  # noqa: F811
    runtime.reset_for_tests()
    rig = rig_factory()
    await _warm(rig)
    container = _real_container(rig, tmp_path)
    rig.governor._container = container
    shared_light = rig.limit(LIGHT)
    low = max(2, shared_light // 2)
    rig.governor._registry.set(LIGHT, low)  # this process cut the pool for a downstream symptom; the shared ramp allows more
    container._downstream_recovering.add(LIGHT)
    await rig.backlog(LIGHT)
    await rig.sample()
    assert container.shared_limits.get(LIGHT) >= shared_light
    for _ in range(2):
        await rig.tick()
    assert rig.limit(LIGHT) > low, "the hold keeps the applied limit down, not the tick's own raises"
    runtime.reset_for_tests()


# -- a tick is all or nothing ---------------------------------------------------------------------------------------------------


def _fingerprint(rig) -> str:
    """Everything a tick may change in the wiring and in its controllers, as text."""
    tick = rig.governor._record
    previous = tick._previous
    return repr((
        previous, sorted(tick._owned, key=str), sorted(tick._differenced, key=str), tick._reasons, tick._lead_seconds,
        {pool: tick._controllers[pool].snapshot() for pool in (HEAVY, LIGHT)},
        rig.governor._incident_pending,
    ))


class _ReaderFailingFor:
    def __init__(self, inner, pool: Pool | None) -> None:
        self.inner, self.pool = inner, pool

    def observe(self, sample) -> None:
        self.inner.observe(sample)

    def read(self, pool: Pool, unlanded: dict[Pool, int]) -> object:
        if pool is self.pool:
            raise RuntimeError(f"memory reading failed for {pool.value}")
        return self.inner.read(pool, unlanded)


class _Failing:
    """A controller that fails on its step and otherwise is the real one."""

    def __init__(self, inner) -> None:
        self.inner = inner

    limit = property(lambda self: self.inner.limit)
    reason = property(lambda self: self.inner.reason)
    growth_threshold = property(lambda self: self.inner.growth_threshold)

    def step(self, signals):  # noqa: ANN202
        raise RuntimeError("controller step failed")

    def on_policy_shrink(self, *a, **kw) -> None:
        self.inner.on_policy_shrink(*a, **kw)

    def commit(self, applied: int) -> None:
        self.inner.commit(applied)

    def snapshot(self) -> object:
        return self.inner.snapshot()

    def restore(self, state: object) -> None:
        self.inner.restore(state)


@pytest.mark.asyncio
async def test_a_light_memory_reading_that_fails_leaves_the_heavy_pool_as_it_was(rig_factory) -> None:  # noqa: F811
    rig = rig_factory()
    await _warm(rig)
    tick = rig.governor._record
    heavy = tick._controllers[HEAVY]
    rig.governor.report_memory_incident("test")  # the heavy pool's controller would cut on it, and hold off
    before = (heavy.limit, heavy.reason, heavy.growth_threshold, rig.governor._incident_pending, repr(tick._previous), tick._owned)
    tick._memory = _ReaderFailingFor(tick._memory, LIGHT)
    with pytest.raises(RuntimeError):
        await rig.tick()
    assert (heavy.limit, heavy.reason, heavy.growth_threshold, rig.governor._incident_pending, repr(tick._previous), tick._owned) == before
    tick._memory = tick._memory.inner
    await rig.tick()  # the retry still has the incident
    assert heavy.limit < before[0], "and the heavy pool takes the cut now"
    assert rig.governor._incident_pending is False


_POINTS = ["keys", "lead", "writes", "feedback", "heavy_memory", "light_memory", "heavy_step", "light_step"]


@pytest.mark.asyncio
@pytest.mark.parametrize("point", _POINTS)
async def test_a_tick_that_fails_at_any_step_leaves_every_piece_of_state_as_it_was(rig_factory, point) -> None:  # noqa: F811
    rig = rig_factory()
    await _warm(rig)
    await rig.backlog(HEAVY, 4, land=False)
    await rig.backlog(LIGHT, 4, land=False)
    await _throttled(rig)
    rig.governor.report_memory_incident("test")
    rig.clock.now += 1.0
    await rig.governor._sample_once()
    tick = rig.governor._record
    before = _fingerprint(rig)

    def boom(*_a: object, **_k: object) -> object:
        raise RuntimeError(f"{point} failed")

    if point in {"keys", "lead", "writes", "feedback"}:
        source = getattr(tick._sources, point)
        original = source.snapshot
        source.snapshot = boom  # type: ignore[method-assign]
    elif point.endswith("_memory"):
        tick._memory = _ReaderFailingFor(tick._memory, HEAVY if point.startswith("heavy") else LIGHT)
    else:
        pool = HEAVY if point.startswith("heavy") else LIGHT
        tick._controllers[pool] = _Failing(tick._controllers[pool])
    rig.clock.now += 1.0
    with pytest.raises(RuntimeError):
        await rig.governor.record_tick()
    if point in {"keys", "lead", "writes", "feedback"}:
        source.snapshot = original  # type: ignore[method-assign]
    assert _fingerprint(rig) == before, f"a failure at {point} left state changed"
