"""The autotuner observes, decides one step, applies it, and re-measures on the next report."""

from __future__ import annotations

import logging
from typing import Never

from app.services.vector_db.const.const import WRITE_PATH_PAYLOAD_INDEX_FIELDS
from app.services.vector_db.layout_autotune.autotuner import EVENT, LayoutAutotuner
from app.services.vector_db.layout_autotune.model import (
    BALANCED_HNSW_MEMORY,
    BALANCED_QUANTIZATION,
    LayoutSnapshot,
    Rung,
)
from app.services.vector_db.layout_autotune.rebuild_gate import SharedRebuildGate
from app.services.vector_db.layout_autotune.settings import AutotuneSettings, Mode
from app.services.vector_db.models import MemoryTier

from .fakes import report, snapshot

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
        self.snapshots[name] = snapshot(name, quantization=snap.quantization, cold=snap.cold_payload_indexes | set(fields))

    async def set_dense_quantization(self, name, quantization, hnsw_memory) -> None:
        self.calls.append(("quantization", name, quantization, hnsw_memory))
        self.snapshots[name] = snapshot(name, quantization=quantization, cold=self.snapshots[name].cold_payload_indexes)
        self.running[name] = True


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def tuner(settings: AutotuneSettings | None = None, clock: Clock | None = None) -> LayoutAutotuner:
    return LayoutAutotuner(LOG, settings=lambda: settings or AutotuneSettings(min_interval_s=3600),
                           clock=clock or Clock())


async def test_a_short_layout_walks_the_ladder_one_step_per_report() -> None:
    store, clock = FakeTunable(), Clock()
    t = tuner(clock=clock)

    first = await t(report(), store)
    assert first is not None and first.rung.rung == Rung.COLD_WRITE_INDEXES
    assert store.calls == [("tier", "records", WRITE_PATH_PAYLOAD_INDEX_FIELDS, MemoryTier.COLD)]

    second = await t(report(), store)
    assert second.rung.rung == Rung.TURBO_2BIT
    assert store.calls[-1] == ("quantization", "records", BALANCED_QUANTIZATION, BALANCED_HNSW_MEMORY)

    third = await t(report(), store)
    assert third.reason == "exhausted" and len(store.calls) == 2


async def test_the_cold_step_moves_only_the_write_indexes_the_collection_has_warm() -> None:
    """A missing index would be built by the store, and one already cold needs nothing."""
    one = sorted(WRITE_PATH_PAYLOAD_INDEX_FIELDS)[0]
    other = sorted(WRITE_PATH_PAYLOAD_INDEX_FIELDS)[1]
    store = FakeTunable(records=snapshot(indexed=frozenset({one, other}), cold=frozenset({other})))
    decision = await tuner()(report(), store)
    assert decision is not None and decision.rung.rung == Rung.COLD_WRITE_INDEXES
    assert store.calls == [("tier", "records", frozenset({one}), MemoryTier.COLD)]


async def test_a_rebuild_in_progress_waits_then_the_interval_holds_the_next() -> None:
    store, clock = FakeTunable(), Clock()
    t = tuner(AutotuneSettings(min_interval_s=3600, allow_lossy=True), clock)
    await t(report(), store)
    await t(report(), store)
    assert (await t(report(), store)).reason == "rebuild_running"
    store.running["records"] = False
    clock.now += 60
    assert (await t(report(), store)).reason == "waiting_interval"
    clock.now += 3600
    assert (await t(report(), store)).rung.rung == Rung.TURBO_1BIT


async def test_a_layout_that_fits_is_not_even_read() -> None:
    store = FakeTunable()

    async def refuse(name) -> Never:
        raise AssertionError("read a collection that fits")

    store.layout_snapshot = refuse  # type: ignore[method-assign]
    assert (await tuner()(report("ok"), store)).reason == "fits"


async def test_plan_mode_decides_but_changes_nothing() -> None:
    store = FakeTunable()
    decision = await tuner(AutotuneSettings(mode=Mode.PLAN))(report(), store)
    assert decision.acts and store.calls == []


async def test_a_store_that_cannot_retune_is_ignored() -> None:
    assert await tuner()(report(), object()) is None


async def test_off_does_not_touch_the_store() -> None:
    assert await tuner(AutotuneSettings(mode=Mode.OFF))(report(), FakeTunable()) is None


async def test_a_failing_store_is_logged_not_raised(caplog) -> None:
    store = FakeTunable()

    async def broken(name, fields, tier) -> Never:
        raise RuntimeError("down")

    store.set_payload_index_tier = broken  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        assert await tuner()(report(), store) is None
    assert EVENT in caplog.text


async def test_the_largest_collection_is_rebuilt_first() -> None:
    store = FakeTunable(records=snapshot("records", cold=WRITE_PATH_PAYLOAD_INDEX_FIELDS),
                        entities=snapshot("entities", cold=WRITE_PATH_PAYLOAD_INDEX_FIELDS))
    decision = await tuner()(report(collections={"entities": 1 << 20, "records": 10 << 30}), store)
    assert decision.collection == "records"


async def test_a_repeated_no_op_is_logged_quietly(caplog) -> None:
    store = FakeTunable(records=snapshot("records", cold=WRITE_PATH_PAYLOAD_INDEX_FIELDS))
    store.running["records"] = True
    t = tuner()
    with caplog.at_level(logging.INFO, logger=LOG.name):
        await t(report(), store)
        await t(report(), store)
    assert caplog.text.count(EVENT) == 1


async def test_an_operator_owned_layout_is_reported_not_changed() -> None:
    store = FakeTunable()
    decision = await tuner(AutotuneSettings(operator_owned=True))(report(), store)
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


BOTH = {"records": 10 << 30, "entities": 1 << 30}


def two_collections() -> FakeTunable:
    return FakeTunable(records=snapshot("records", cold=WRITE_PATH_PAYLOAD_INDEX_FIELDS),
                       entities=snapshot("entities", cold=WRITE_PATH_PAYLOAD_INDEX_FIELDS))


async def test_a_second_pod_does_not_start_another_rebuild_within_the_interval() -> None:
    store, clock, config = two_collections(), Clock(), FakeConfig()
    first, second = pods(config, clock)
    assert (await first(report(collections=BOTH), store)).collection == "records"
    store.running["records"] = False  # finished, or between segments and not yet queued
    decision = await second(report(collections=BOTH), store)
    assert decision.reason == "waiting_interval" and len(store.calls) == 1


async def test_a_restarted_pod_remembers_the_last_rebuild() -> None:
    store, clock, config = two_collections(), Clock(), FakeConfig()
    await pods(config, clock, 1)[0](report(collections=BOTH), store)
    store.running["records"] = False
    assert (await pods(config, clock, 1)[0](report(collections=BOTH), store)).reason == "waiting_interval"


async def test_the_claim_is_taken_atomically_even_when_both_read_none() -> None:
    config, clock = FakeConfig(), Clock()
    a, b = SharedRebuildGate(config, clock=clock), SharedRebuildGate(config, clock=clock)
    assert await a.seconds_since_last_rebuild() is None and await b.seconds_since_last_rebuild() is None
    assert [await a.claim(3600), await b.claim(3600)] == [True, False]


async def test_an_unreachable_claim_store_starts_no_rebuild(caplog) -> None:
    store, clock = two_collections(), Clock()
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        assert await pods(FakeConfig(fail=True), clock, 1)[0](report(collections=BOTH), store) is None
    assert store.calls == [] and EVENT in caplog.text
