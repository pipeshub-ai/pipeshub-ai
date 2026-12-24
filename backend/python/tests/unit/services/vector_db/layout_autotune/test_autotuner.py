"""The autotuner observes, decides one step, applies it, and re-measures on the next report."""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Never

from app.services.vector_db.const.const import WRITE_PATH_PAYLOAD_INDEX_FIELDS
from app.services.vector_db.layout_autotune.autotuner import (
    BASE_WINDOW_S,
    EVENT,
    LayoutAutotuner,
)
from app.services.vector_db.layout_autotune.model import (
    LayoutSnapshot,
    Rung,
    Tier,
)
from app.services.vector_db.layout_autotune.planner import current_tier
from app.services.vector_db.layout_autotune.rebuild_gate import SharedRebuildGate
from app.services.vector_db.layout_autotune.settings import AutotuneSettings, Mode
from app.services.vector_db.models import (
    DenseQuantization,
    MemoryTier,
    QuantizationType,
    TurboBits,
    VectorDBMemoryReport,
)

from .fakes import GIB, TURBO_2BIT, footprint, report, snapshot

COLD_2BIT = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS2, memory=MemoryTier.COLD)


def cold(name: str = "records", **kwargs) -> LayoutSnapshot:
    """The test site's layout: codes and graph cold."""
    return snapshot(name, quantization=COLD_2BIT, hnsw=MemoryTier.COLD, **kwargs)


def pinned(name: str = "records", **kwargs) -> LayoutSnapshot:
    return snapshot(name, quantization=TURBO_2BIT, hnsw=MemoryTier.CACHED, **kwargs)


def fits(**kwargs) -> object:
    return report(bytes_per_code=384, **kwargs)


def tight() -> object:
    """5M points in 4 GiB: only the write-indexes-cold tier fits."""
    return report(collections={"records": 5_000_000}, bytes_per_code=384, budget=4 * GIB)

LOG = logging.getLogger("test.autotune")


class FakeTunable:
    """A store that changes its own layout the way Qdrant would, recording each call."""

    def __init__(self, **collections) -> None:
        self.snapshots = collections or {"records": snapshot()}
        self.running: dict[str, bool | None] = {}
        self.calls: list[tuple] = []

    async def layout_snapshot(self, name: str) -> LayoutSnapshot | None:
        return self.snapshots.get(name)

    async def layout_rebuild_running(self, name: str) -> bool | None:
        return self.running.get(name, False)

    async def set_payload_index_tier(self, name, fields, tier) -> None:
        self.calls.append(("tier", name, frozenset(fields), tier))
        snap = self.snapshots[name]
        self.snapshots[name] = snapshot(name, quantization=snap.quantization, hnsw=snap.hnsw_memory,
                                        cold=snap.cold_payload_indexes | set(fields))

    async def set_dense_quantization(self, name, quantization, hnsw_memory) -> None:
        self.calls.append(("quantization", name, quantization, hnsw_memory))
        self.snapshots[name] = snapshot(name, quantization=quantization, hnsw=hnsw_memory,
                                        cold=self.snapshots[name].cold_payload_indexes)
        self.running[name] = True


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def tuner(settings: AutotuneSettings | None = None, clock: Clock | None = None) -> LayoutAutotuner:
    return LayoutAutotuner(LOG, settings=lambda: settings or AutotuneSettings(min_interval_s=3600),
                           clock=clock or Clock())


async def test_a_cold_site_is_pinned_once_and_then_left_alone() -> None:
    store = FakeTunable(records=cold())
    t = tuner(AutotuneSettings(min_interval_s=3600, quantization_owned=True))
    first = await t(fits(status="layout_cold"), store)
    assert first.rung.rung == Rung.DENSE_LAYOUT and first.tier == Tier.PINNED
    assert store.calls == [("quantization", "records", TURBO_2BIT, MemoryTier.CACHED)]
    store.running["records"] = False
    assert (await t(fits(status="ok"), store)).reason == "fits" and len(store.calls) == 1


async def test_a_store_past_its_budget_steps_down_one_change_per_report() -> None:
    store, clock = FakeTunable(records=pinned()), Clock()
    t = tuner(clock=clock)
    first = await t(tight(), store)
    assert first.rung.rung == Rung.COLD_WRITE_INDEXES and first.tier == Tier.COLD_WRITE_INDEXES
    assert store.calls == [("tier", "records", WRITE_PATH_PAYLOAD_INDEX_FIELDS, MemoryTier.COLD)]
    second = await t(tight(), store)
    assert second.rung.rung == Rung.DENSE_LAYOUT
    assert store.calls[-1][2].memory == MemoryTier.CACHED and store.calls[-1][3] == MemoryTier.CACHED
    store.running["records"] = False
    assert (await t(tight(), store)).reason == "fits" and len(store.calls) == 2


async def test_the_cold_step_moves_only_the_write_indexes_the_collection_has_warm() -> None:
    """A missing index would be built by the store, and one already cold needs nothing."""
    one = sorted(WRITE_PATH_PAYLOAD_INDEX_FIELDS)[0]
    other = sorted(WRITE_PATH_PAYLOAD_INDEX_FIELDS)[1]
    store = FakeTunable(records=pinned(indexed=frozenset({one, other}), cold=frozenset({other})))
    decision = await tuner()(tight(), store)
    assert decision is not None and decision.rung.rung == Rung.COLD_WRITE_INDEXES
    assert store.calls == [("tier", "records", frozenset({one}), MemoryTier.COLD)]


async def test_a_rebuild_in_progress_waits_then_the_interval_holds_the_next() -> None:
    store, clock = FakeTunable(records=cold("records"), entities=cold("entities")), Clock()
    both = fits(collections={"records": 1_000_000, "entities": 50_000})
    t = tuner(AutotuneSettings(min_interval_s=3600), clock)
    assert (await t(both, store)).collection == "records"
    assert (await t(both, store)).reason == "rebuild_running"
    store.running["records"] = False
    clock.now += 60
    assert (await t(both, store)).reason == "waiting_interval"
    clock.now += 3600
    decision = await t(both, store)
    assert decision.rung.rung == Rung.DENSE_LAYOUT and decision.collection == "entities"


async def test_a_report_without_a_budget_is_not_even_read() -> None:
    store = FakeTunable()

    async def refuse(name) -> Never:
        raise AssertionError("read a collection with no budget to compare with")

    store.layout_snapshot = refuse  # type: ignore[method-assign]
    assert (await tuner()(report("unknown", budget=None), store)).reason == "no_budget"


async def test_plan_mode_decides_but_changes_nothing() -> None:
    store = FakeTunable(records=cold())
    decision = await tuner(AutotuneSettings(mode=Mode.PLAN))(fits(), store)
    assert decision.acts and store.calls == []


async def test_a_store_that_cannot_retune_is_ignored() -> None:
    assert await tuner()(report(), object()) is None


async def test_off_does_not_touch_the_store() -> None:
    assert await tuner(AutotuneSettings(mode=Mode.OFF))(report(), FakeTunable()) is None


async def test_a_failing_store_is_logged_not_raised(caplog) -> None:
    store = FakeTunable(records=pinned())

    async def broken(name, fields, tier) -> Never:
        raise RuntimeError("down")

    store.set_payload_index_tier = broken  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        assert await tuner()(tight(), store) is None
    assert EVENT in caplog.text


async def test_the_largest_collection_is_rebuilt_first() -> None:
    store = FakeTunable(records=cold("records"), entities=cold("entities"))
    decision = await tuner()(fits(collections={"entities": 50_000, "records": 1_000_000}), store)
    assert decision.collection == "records"


async def test_a_repeated_no_op_is_logged_quietly(caplog) -> None:
    store = FakeTunable(records=cold())
    store.running["records"] = True
    t = tuner()
    with caplog.at_level(logging.INFO, logger=LOG.name):
        await t(fits(), store)
        await t(fits(), store)
    assert caplog.text.count(EVENT) == 1


async def test_an_operator_owned_layout_is_reported_not_changed() -> None:
    store = FakeTunable(records=cold())
    decision = await tuner(AutotuneSettings(operator_owned=True))(fits(), store)
    assert decision.reason == "operator_owned" and store.calls == []


class FakeConfig:
    """``create_config_if_absent`` as the stores give it: atomic, first caller wins."""

    def __init__(self, *, fail: bool = False) -> None:
        self.values: dict[str, object] = {}
        self.fail = fail

    async def get_config(self, key, use_cache=False, raise_on_error=False) -> object:
        if self.fail:
            raise ConnectionError("store down")
        return self.values.get(key)

    async def create_config_if_absent(self, key, value, *, ttl_seconds=None) -> bool:
        if self.fail:
            raise ConnectionError("store down")
        if key in self.values:
            return False
        self.values[key] = value
        return True


def pods(config: FakeConfig, clock: Clock, n: int = 2) -> list[LayoutAutotuner]:
    return [LayoutAutotuner(LOG, settings=lambda: AutotuneSettings(min_interval_s=3600),
                            rebuild_gate=SharedRebuildGate(config, clock=clock), clock=clock) for _ in range(n)]


BOTH = {"records": 1_000_000, "entities": 50_000}


def two_collections() -> FakeTunable:
    return FakeTunable(records=cold("records"), entities=cold("entities"))


async def test_a_second_pod_does_not_start_another_rebuild_within_the_interval() -> None:
    store, clock, config = two_collections(), Clock(), FakeConfig()
    first, second = pods(config, clock)
    assert (await first(fits(collections=BOTH), store)).collection == "records"
    store.running["records"] = False  # finished, or between segments and not yet queued
    decision = await second(fits(collections=BOTH), store)
    assert decision.reason == "waiting_interval" and len(store.calls) == 1


async def test_a_restarted_pod_remembers_the_last_rebuild() -> None:
    store, clock, config = two_collections(), Clock(), FakeConfig()
    await pods(config, clock, 1)[0](fits(collections=BOTH), store)
    store.running["records"] = False
    assert (await pods(config, clock, 1)[0](fits(collections=BOTH), store)).reason == "waiting_interval"


async def test_the_claim_is_taken_atomically_even_when_both_read_none() -> None:
    config, clock = FakeConfig(), Clock()
    a, b = SharedRebuildGate(config, clock=clock), SharedRebuildGate(config, clock=clock)
    assert await a.seconds_since_last_rebuild() is None and await b.seconds_since_last_rebuild() is None
    assert [await a.claim(3600), await b.claim(3600)] == [True, False]


async def test_an_unreachable_claim_store_starts_no_rebuild(caplog) -> None:
    store, clock = two_collections(), Clock()
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        assert await pods(FakeConfig(fail=True), clock, 1)[0](fits(collections=BOTH), store) is None
    assert store.calls == [] and EVENT in caplog.text


async def test_growth_after_an_upgrade_moves_down_without_waiting_the_interval() -> None:
    """Pinned at 1M, then the store grows to 3M within the hour: the move to cached runs at once."""
    store, clock = FakeTunable(records=cold()), Clock()
    t = tuner(AutotuneSettings(min_interval_s=6 * 3600, quantization_owned=True), clock)
    small = report(collections={"records": 1_000_000}, bytes_per_code=384, budget=4 * GIB)
    up = await t(small, store)
    assert up.rung.rung == Rung.DENSE_LAYOUT and up.tier == Tier.PINNED and not up.rung.lighter
    store.running["records"] = False
    clock.now += 600
    grown = report(collections={"records": 3_000_000}, bytes_per_code=384, budget=4 * GIB)
    down = await t(grown, store)
    assert down.reason == "apply" and down.rung.lighter and down.tier == Tier.CACHED
    assert store.calls[-1][2].memory == MemoryTier.CACHED and len(store.calls) == 2
    # The downgrade took no claim: the interval still dates from the upgrade.
    assert await t._gate.seconds_since_last_rebuild() == 600


# QA's churn run (Qdrant 1.20.2, 500k points overwritten in place, budget 800 MiB): the base Qdrant measured at each
# report, in MiB, with the report's time in seconds. The optimizer's build memory lifted it from 256 to 623 MiB.
QA_CHURN_BASES = [(60, 301), (242, 391), (364, 526), (486, 594), (546, 623), (759, 606), (1486, 416), (1547, 358),
                  (1607, 307), (2029, 256)]


def _qa_report(base_mib: int, budget_mib: int = 800) -> VectorDBMemoryReport:
    fp = replace(footprint("records", 500_000, bytes_per_code=384, segments=8, write_indexes=3, search_indexes=4),
                 sparse_index_bytes=0)
    return VectorDBMemoryReport(status="ok", needed_bytes=0, index_bytes=fp.index_bytes, base_bytes=base_mib << 20,
                                available_bytes=budget_mib << 20, available_source="configured", points=500_000, nodes=1,
                                collections=[fp])


async def test_the_optimizers_memory_swings_do_not_move_the_layout_back_and_forth() -> None:
    """QA saw three moves in 27 min at a flat point count: pinned, cached, write indexes cold, pinned again."""
    store, clock = FakeTunable(records=pinned()), Clock()
    start = clock.now
    t = tuner(AutotuneSettings(min_interval_s=0, quantization_owned=True), clock)
    moves = []
    for at, base in QA_CHURN_BASES:
        clock.now = start + at
        decision = await t(_qa_report(base), store)
        store.running["records"] = False
        if decision.acts:
            moves.append((at, decision.tier))
    assert len(moves) <= 1, moves
    assert current_tier(store.snapshots["records"]) == Tier.PINNED


async def test_the_low_water_base_ages_out_of_its_window() -> None:
    store, clock = FakeTunable(records=pinned()), Clock()
    t = tuner(AutotuneSettings(min_interval_s=0, quantization_owned=True), clock)
    await t(_qa_report(256), store)
    clock.now += BASE_WINDOW_S + 1
    decision = await t(_qa_report(700), store)
    # Past the window only the new, higher base counts, and pinned no longer fits it.
    assert decision.acts and decision.tier != Tier.PINNED


async def _replay_qa_churn(budget_mib: int) -> list[tuple[int, Tier]]:
    store, clock = FakeTunable(records=pinned()), Clock()
    start = clock.now
    t = tuner(AutotuneSettings(min_interval_s=0, quantization_owned=True), clock)
    moves = []
    for at, base in QA_CHURN_BASES:
        clock.now = start + at
        decision = await t(_qa_report(base, budget_mib), store)
        store.running["records"] = False
        if decision.acts:
            moves.append((at, decision.tier))
    return moves


async def test_pinned_is_refused_when_the_bases_swing_does_not_fit() -> None:
    """The low-water base leaves out optimizer memory really in use: QA saw anon peak at 857 MiB against an 800 MiB
    budget. Here the low-water base alone fits pinned in 715 MiB, but not with the swing the window has seen, capped at
    one segment (43 MB): once churn lifts the base, pinned is given up, and not taken back while the swing lasts."""
    moves = await _replay_qa_churn(715)
    assert moves and moves[0] == (242, Tier.CACHED)
    assert all(tier != Tier.PINNED for _, tier in moves)


async def test_pinned_stays_when_the_swing_fits_too() -> None:
    assert await _replay_qa_churn(800) == []
