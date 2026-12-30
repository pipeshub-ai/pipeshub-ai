"""The memory figures the record tick sizes growth by: the interface, the default reader, and what happens when there is no figure."""
from __future__ import annotations

import pytest

from app.services.resource_governor.memory_ratio import PRIOR_RATIO
from app.services.resource_governor.models import Pool, ResourceSnapshot
from app.services.resource_governor.policy import (
    INDEX_HEAVY_WORKING_SET_GB,
    INDEX_LIGHT_WORKING_SET_GB,
    MEM_SOFT,
)
from app.services.resource_governor.record_memory import (
    DeclaredMemoryReader,
    MemoryFigures,
    MemoryReader,
    MemorySample,
)

from .test_record_concurrency_wiring import (  # noqa: F401
    HEAVY,
    LIGHT,
    Rig,
    _install,
    _Recording,
    _warm,
    rig_factory,
)

GIB = 2**30
LIMIT_GB = 16.0


def snap(working_set_gb: float | None, *, baseline_gb: float | None = None, limit_gb: float | None = LIMIT_GB) -> ResourceSnapshot:
    return ResourceSnapshot(
        cpu_quota=8.0, cpu_utilisation=0.1, cpu_throttled_ratio=0.0, cpu_pressure=0.0,
        mem_limit_bytes=None if limit_gb is None else int(limit_gb * GIB),
        mem_working_set_bytes=None if working_set_gb is None else int(working_set_gb * GIB),
        mem_working_set_raw_bytes=None if working_set_gb is None else int(working_set_gb * GIB),
        mem_baseline_bytes=None if baseline_gb is None else int(baseline_gb * GIB), source="test",
    )


def sample(working_set_gb: float | None, light: int = 0, heavy: int = 0, **kw) -> MemorySample:
    return MemorySample(snap(working_set_gb, **kw), {LIGHT: light, HEAVY: heavy}, worker_count=1)


class FakeReader:
    """A ``MemoryReader`` that answers what the test says and records what it was shown."""

    def __init__(self, figures: MemoryFigures | None) -> None:
        self.figures, self.samples, self.asked = figures, [], []

    def observe(self, s: MemorySample) -> None:
        self.samples.append(s)

    def read(self, pool: Pool, unlanded) -> MemoryFigures | None:
        self.asked.append((pool, dict(unlanded)))
        return self.figures


# -- the interface ----------------------------------------------------------------------------------------------------------


def test_the_default_reader_and_a_fake_both_satisfy_the_interface() -> None:
    assert isinstance(DeclaredMemoryReader(), MemoryReader)
    assert isinstance(FakeReader(None), MemoryReader)


# -- the default reader, on what main has -----------------------------------------------------------------------------------


def test_the_default_reader_has_no_figure_until_it_has_seen_the_process_idle() -> None:
    reader = DeclaredMemoryReader()
    assert reader.read(LIGHT, {}) is None  # nothing observed
    reader.observe(sample(3.0, light=4))  # records admitted already: no idle reading yet
    assert reader.read(LIGHT, {}) is None


def test_the_default_reader_has_no_figure_when_the_memory_limit_or_the_working_set_is_unknown() -> None:
    reader = DeclaredMemoryReader()
    reader.observe(MemorySample(snap(1.0, limit_gb=None), {LIGHT: 0, HEAVY: 0}))
    assert reader.read(LIGHT, {}) is None
    reader = DeclaredMemoryReader()
    reader.observe(MemorySample(snap(None), {LIGHT: 0, HEAVY: 0}))
    assert reader.read(LIGHT, {}) is None


def test_the_default_reader_sizes_room_from_the_soft_limit_the_idle_reading_and_the_declared_records() -> None:
    reader = DeclaredMemoryReader()
    reader.observe(sample(1.0))  # idle: 1 GiB
    reader.observe(sample(1.0 + 40 * INDEX_LIGHT_WORKING_SET_GB, light=40))  # 40 records using what they declare
    figures = reader.read(LIGHT, {})
    assert figures is not None
    soft = MEM_SOFT * LIMIT_GB
    assert figures.declared_gb == INDEX_LIGHT_WORKING_SET_GB
    assert figures.k_obs == pytest.approx(PRIOR_RATIO)
    # what is left of the soft limit, in light records, beyond the 40 held
    expected = int((soft - 1.0 - 40 * INDEX_LIGHT_WORKING_SET_GB) / INDEX_LIGHT_WORKING_SET_GB)
    assert figures.room == pytest.approx(expected, abs=1)
    assert figures.dynamic_headroom_gb == pytest.approx(soft - (1.0 + 40 * INDEX_LIGHT_WORKING_SET_GB))


def test_a_pool_is_over_committed_when_the_records_use_more_than_the_soft_limit_holds() -> None:
    reader = DeclaredMemoryReader()
    reader.observe(sample(1.0))
    reader.observe(sample(MEM_SOFT * LIMIT_GB + 1.0, light=10))
    assert reader.read(LIGHT, {}).room < 0


def test_records_using_more_than_they_declare_raise_the_ratio_and_shrink_the_room() -> None:
    reader = DeclaredMemoryReader()
    reader.observe(sample(1.0))
    reader.observe(sample(1.0 + 20 * INDEX_LIGHT_WORKING_SET_GB, light=20))
    honest = reader.read(LIGHT, {})
    heavier = DeclaredMemoryReader()
    heavier.observe(sample(1.0))
    heavier.observe(sample(1.0 + 20 * INDEX_LIGHT_WORKING_SET_GB * 4, light=20))  # each uses four times what it declares
    fat = heavier.read(LIGHT, {})
    assert fat.k_obs == pytest.approx(4.0, rel=0.01) and fat.k_hat >= 4.0 - 1e-6
    assert fat.room < honest.room


class _Ledger:
    """A ledger that holds a fixed figure and records the ratio the reader prices it at."""

    def __init__(self, outstanding_gb: float) -> None:
        self.outstanding_gb, self.asked_ratio = outstanding_gb, None

    def outstanding_bytes(self, now: float | None = None, *, ratio: float | None = None) -> int:
        self.asked_ratio = ratio
        return int(self.outstanding_gb * GIB)


def test_records_still_landing_are_charged_from_the_ledger_before_anything_new_is_admitted() -> None:
    ledger = _Ledger(0.0)
    reader = DeclaredMemoryReader(ledger)  # type: ignore[arg-type]
    reader.observe(sample(1.0))
    reader.observe(sample(1.0 + 20 * INDEX_LIGHT_WORKING_SET_GB, light=20))
    without = reader.read(LIGHT, {})
    ledger.outstanding_gb = 4.0
    with_landing = reader.read(LIGHT, {LIGHT: 10})
    assert with_landing.room < without.room
    assert ledger.asked_ratio is not None  # priced at the reader's own ratio, not the ledger's
    assert reader.read(LIGHT, {LIGHT: 99}).room == with_landing.room  # a count of records is not memory: only the ledger's figure counts


def test_the_ratio_falls_back_towards_the_prior_when_records_use_what_they_declare_again() -> None:
    reader = DeclaredMemoryReader()
    reader.observe(sample(1.0))
    reader.observe(sample(1.0 + 20 * INDEX_LIGHT_WORKING_SET_GB * 4, light=20))
    high = reader.read(LIGHT, {}).k_hat
    for _ in range(200):
        reader.observe(sample(1.0 + 20 * INDEX_LIGHT_WORKING_SET_GB, light=20))
    assert reader.read(LIGHT, {}).k_hat < high and reader.read(LIGHT, {}).k_hat >= PRIOR_RATIO


def test_a_calibrated_baseline_is_the_floor_of_the_idle_reading() -> None:
    reader = DeclaredMemoryReader()
    reader.observe(sample(1.0, baseline_gb=2.0))
    reader.observe(sample(2.0 + 10 * INDEX_HEAVY_WORKING_SET_GB, heavy=10, baseline_gb=2.0))
    assert reader.read(HEAVY, {}).k_obs == pytest.approx(PRIOR_RATIO, rel=0.02)


def test_the_heavy_pool_is_sized_by_its_own_declared_record() -> None:
    reader = DeclaredMemoryReader()
    reader.observe(sample(1.0))
    assert reader.read(HEAVY, {}).declared_gb == INDEX_HEAVY_WORKING_SET_GB


def test_an_idle_reading_needs_every_pool_empty_parse_workers_included() -> None:
    reader = DeclaredMemoryReader()
    # a 3 GiB parse is running (the index gates are empty): that memory is not the process's own
    reader.observe(MemorySample(snap(4.0), {LIGHT: 0, HEAVY: 0, Pool.HEAVY_PARSE: 1}))
    assert reader.read(LIGHT, {}) is None
    reader.observe(MemorySample(snap(1.0), {LIGHT: 0, HEAVY: 0, Pool.HEAVY_PARSE: 0, Pool.LIGHT_PARSE: 0}))
    reader.observe(MemorySample(snap(1.0 + 20 * INDEX_LIGHT_WORKING_SET_GB * 4, ), {LIGHT: 20}))
    assert reader.read(LIGHT, {}).k_obs == pytest.approx(4.0, rel=0.01)


def test_the_idle_reading_never_rises() -> None:
    reader = DeclaredMemoryReader()
    reader.observe(sample(1.0))
    reader.observe(sample(3.0))  # empty again, but 2 GiB higher: memory left behind, not idle
    reader.observe(sample(1.0 + 20 * INDEX_LIGHT_WORKING_SET_GB * 4, light=20))
    assert reader.read(LIGHT, {}).k_obs == pytest.approx(4.0, rel=0.01)


def test_a_build_that_still_counted_a_previous_processs_memory_recovers_at_the_next_empty_sample() -> None:
    """A restart while the cgroup still holds the old process's memory: the build-time reading is high, a later empty sample is not."""
    held = DeclaredMemoryReader()
    held.observe(sample(4.0))  # 3 GiB of the previous process's memory still counted
    held.observe(sample(4.0 + 20 * INDEX_LIGHT_WORKING_SET_GB, light=20))
    stuck = held.read(LIGHT, {}).room
    recovered = DeclaredMemoryReader()
    recovered.observe(sample(4.0))
    recovered.observe(sample(1.0))  # the old memory is gone and nothing is in use: the true idle
    recovered.observe(sample(1.0 + 20 * INDEX_LIGHT_WORKING_SET_GB, light=20))
    truth = DeclaredMemoryReader()
    truth.observe(sample(1.0))
    truth.observe(sample(1.0 + 20 * INDEX_LIGHT_WORKING_SET_GB, light=20))
    assert recovered.read(LIGHT, {}).room == truth.read(LIGHT, {}).room
    assert recovered.read(LIGHT, {}).room > stuck + 100  # 3 GiB of room, in light records


def test_the_learned_ratio_still_charges_records_whose_memory_reads_low_for_a_moment() -> None:
    reader = DeclaredMemoryReader()
    reader.observe(sample(1.0))
    reader.observe(sample(1.0 + 20 * INDEX_LIGHT_WORKING_SET_GB * 4, light=20))  # records use four times what they declare
    reader.observe(sample(1.0 + 20 * INDEX_LIGHT_WORKING_SET_GB, light=20))  # a sample where the same records read as honest
    figures = reader.read(LIGHT, {})
    k = PRIOR_RATIO + (4.0 - PRIOR_RATIO) * 0.98
    assert figures.k_hat == pytest.approx(k)
    soft = MEM_SOFT * LIMIT_GB
    # the static arm charges every admitted record at its declared size times the learned ratio
    expected = (soft - 1.0 - k * 20 * INDEX_LIGHT_WORKING_SET_GB) / (k * INDEX_LIGHT_WORKING_SET_GB)
    assert figures.room == pytest.approx(expected, abs=1)


def test_the_workers_sharing_the_cgroup_each_get_their_share() -> None:
    reader = DeclaredMemoryReader()
    reader.observe(MemorySample(snap(1.0), {LIGHT: 0, HEAVY: 0}, worker_count=2))
    reader.observe(MemorySample(snap(1.0 + 2 * 20 * INDEX_LIGHT_WORKING_SET_GB), {LIGHT: 20, HEAVY: 0}, worker_count=2))
    figures = reader.read(LIGHT, {})
    soft = MEM_SOFT * LIMIT_GB
    headroom = soft - (1.0 + 2 * 20 * INDEX_LIGHT_WORKING_SET_GB)
    assert figures.k_obs == pytest.approx(PRIOR_RATIO)
    assert figures.dynamic_headroom_gb == pytest.approx(headroom / 2)
    assert figures.room == pytest.approx(headroom / 2 / INDEX_LIGHT_WORKING_SET_GB, abs=1)


# -- through the tick -------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_tick_shows_its_reader_each_policy_sample_and_asks_it_per_pool(rig_factory) -> None:  # noqa: F811
    reader = FakeReader(MemoryFigures(room=50, dynamic_headroom_gb=5.0, declared_gb=0.02, k_hat=1.0, k_obs=1.0))
    rig = rig_factory(memory=reader)
    await _warm(rig)
    assert reader.samples, "the policy sample reached the reader"
    await rig.tick()
    assert {p for p, _ in reader.asked} == {LIGHT, HEAVY}
    recording = _Recording(rig.governor._record._controllers[LIGHT])
    _install(rig, LIGHT, recording)
    await rig.tick()
    seen = recording.seen[-1]
    assert (seen.room, seen.dynamic_headroom, seen.declared_per_record, seen.k_obs) == (50, 5.0, 0.02, 1.0)


@pytest.mark.asyncio
async def test_a_pool_with_no_memory_figure_is_deferred_to_the_policy_and_never_grows_blind(rig_factory) -> None:  # noqa: F811
    rig = rig_factory(memory=FakeReader(None))
    await _warm(rig)
    await rig.backlog(LIGHT)
    recording = _Recording(rig.governor._record._controllers[LIGHT])
    _install(rig, LIGHT, recording)
    for _ in range(4):
        await rig.tick()
    assert all(s.room is None for s in recording.seen)
    assert LIGHT not in rig.governor._record.owned, "no figure: the controller does not own the pool"
    assert rig.governor.stats()["records"]["pools"][LIGHT.value]["reason"] == "missing"


@pytest.mark.asyncio
async def test_the_default_reader_lets_the_tick_own_and_raise_a_pool_on_main(rig_factory) -> None:  # noqa: F811
    rig = rig_factory()  # the default reader, with nothing but what main has
    await _warm(rig)
    start = rig.limit(LIGHT)
    await rig.backlog(LIGHT)
    await rig.tick()
    await rig.tick()  # the first tick waits for the warm-start records to land
    assert LIGHT in rig.governor._record.owned
    assert rig.limit(LIGHT) > start


@pytest.mark.asyncio
async def test_in_the_production_order_the_first_sample_sees_records_already_admitted_and_the_tick_still_owns_the_pool(rig_factory) -> None:  # noqa: F811
    """The governor samples memory when it is built; consumers admit; the first policy sample comes one interval later."""
    rig = rig_factory()  # no _warm(): nothing is sampled with the gates empty after construction
    start = rig.limit(LIGHT)
    await rig.backlog(LIGHT)  # records are admitted before the first policy sample
    assert rig.gates[LIGHT].in_use > 0
    await rig.sample()
    await rig.tick()
    await rig.tick()  # the first tick of a pool only takes a baseline
    await rig.tick()
    assert LIGHT in rig.governor._record.owned, rig.governor.stats()["records"]["pools"][LIGHT.value]
    assert rig.limit(LIGHT) > start


@pytest.mark.asyncio
async def test_a_running_parse_keeps_the_governor_from_lowering_the_idle_reading(rig_factory) -> None:  # noqa: F811
    """Through the governor: the index gates are empty but a parse is running, so that sample is not an idle one."""
    reader = DeclaredMemoryReader()
    rig = rig_factory(memory=reader, build_gb=4.0)  # the build counted memory that is not the process's own
    soft = MEM_SOFT * 64.0
    parse = await rig.gates[Pool.HEAVY_PARSE].acquire()
    assert parse is not None
    rig.probe._snapshots = [snap(2.0, limit_gb=64.0)]  # 2 GiB with a parse running: not idle
    await rig.sample()
    assert reader.read(LIGHT, {}).room == pytest.approx((soft - 4.0) / INDEX_LIGHT_WORKING_SET_GB, abs=1)
    rig.gates[Pool.HEAVY_PARSE].release(permit=parse)
    rig.probe._snapshots = [snap(2.0, limit_gb=64.0)]
    rig.clock.now += 15.0
    await rig.sample()  # now every gate is empty: the reading falls
    assert reader.read(LIGHT, {}).room == pytest.approx((soft - 2.0) / INDEX_LIGHT_WORKING_SET_GB, abs=1)
