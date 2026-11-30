"""The ladder: which step comes next, and every guard that holds it back."""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.services.vector_db.layout_autotune.model import (
    BALANCED_QUANTIZATION,
    Decision,
    LayoutSnapshot,
    Rung,
)
from app.services.vector_db.layout_autotune.planner import (
    LADDER,
    plan_next_step,
    rung_done,
)
from app.services.vector_db.layout_autotune.settings import AutotuneSettings, Mode
from app.services.vector_db.models import (
    DenseQuantization,
    MemoryTier,
    QuantizationType,
    TurboBits,
)

from .fakes import (
    BINARY_1BIT,
    INT8,
    TURBO_1BIT,
    TURBO_2BIT,
    cold_write_indexes,
    snapshot,
)

HOURS = 3600.0


def plan(snapshots, *, settings=None, status="insufficient", running=None, since=None) -> Decision:
    return plan_next_step(
        status=status,
        snapshots=snapshots,
        settings=settings or AutotuneSettings(),
        rebuild_running={s.collection: False for s in snapshots} if running is None else running,
        seconds_since_last_rebuild=since,
    )


class TestWhenNothingRuns:
    @pytest.mark.parametrize("status", ["ok", "unknown"])
    def test_a_layout_that_fits_or_is_unmeasured_is_left_alone(self, status) -> None:
        assert plan([snapshot()], status=status).reason == "fits"

    def test_off_does_nothing(self) -> None:
        assert plan([snapshot()], settings=AutotuneSettings(mode=Mode.OFF)).reason == "off"

    def test_an_operator_chosen_layout_is_never_overridden(self) -> None:
        decision = plan([snapshot()], settings=AutotuneSettings(operator_owned=True))
        assert decision.reason == "operator_owned" and not decision.acts


class TestLadder:
    def test_cold_write_indexes_comes_first(self) -> None:
        decision = plan([snapshot()])
        assert decision.rung is not None and decision.rung.rung == Rung.COLD_WRITE_INDEXES
        assert not decision.rung.rebuilds

    def test_then_turbo_2bit_which_keeps_accuracy(self) -> None:
        decision = plan([cold_write_indexes()])
        assert decision.rung is not None and decision.rung.rung == Rung.TURBO_2BIT
        assert decision.rung.rebuilds and not decision.rung.lossy

    def test_1bit_is_lossy_and_needs_permission(self) -> None:
        blocked = plan([cold_write_indexes(quantization=TURBO_2BIT)])
        assert blocked.reason == "exhausted"
        assert "turbo_1bit:lossy_not_allowed" in blocked.skipped
        allowed = plan([cold_write_indexes(quantization=TURBO_2BIT)], settings=AutotuneSettings(allow_lossy=True))
        assert allowed.rung is not None and allowed.rung.rung == Rung.TURBO_1BIT

    def test_a_lighter_layout_is_never_made_heavier(self) -> None:
        # Staging's hand-applied 1-bit binary would need more RAM at 2 bits.
        assert plan([cold_write_indexes(quantization=BINARY_1BIT)]).reason == "exhausted"
        assert plan([cold_write_indexes(quantization=TURBO_1BIT)],
                    settings=AutotuneSettings(allow_lossy=True)).reason == "exhausted"

    def test_the_cheap_rung_runs_on_every_collection_before_any_rebuild(self) -> None:
        decision = plan([cold_write_indexes("records"), snapshot("entities")])
        assert decision.rung is not None and decision.rung.rung == Rung.COLD_WRITE_INDEXES
        assert decision.collection == "entities"

    def test_the_largest_collection_is_rebuilt_first(self) -> None:
        decision = plan([cold_write_indexes("records"), cold_write_indexes("entities")])
        assert decision.collection == "records"

    def test_write_indexes_a_collection_lacks_do_not_hold_the_rung(self) -> None:
        only_filters = frozenset({"metadata.orgId", "connectorIds"})
        assert rung_done(LADDER[0], snapshot(indexed=only_filters))


class TestGuards:
    def test_a_running_rebuild_blocks_the_next(self) -> None:
        decision = plan([cold_write_indexes()], running={"records": True})
        assert decision.reason == "rebuild_running" and not decision.acts

    def test_a_rebuild_on_another_collection_blocks_too(self) -> None:
        snaps = [cold_write_indexes("records"), cold_write_indexes(quantization=TURBO_2BIT, name="entities")]
        decision = plan(snaps, running={"records": False, "entities": True})
        assert decision.reason == "rebuild_running"

    def test_an_unknown_rebuild_state_counts_as_running(self) -> None:
        assert plan([cold_write_indexes()], running={"records": None}).reason == "rebuild_running"

    def test_the_cheap_rung_is_not_held_by_a_running_rebuild(self) -> None:
        decision = plan([snapshot()], running={"records": True})
        assert decision.rung is not None and decision.rung.rung == Rung.COLD_WRITE_INDEXES

    def test_rebuilds_are_spaced_by_the_minimum_interval(self) -> None:
        settings = AutotuneSettings(min_interval_s=6 * HOURS)
        snaps = [cold_write_indexes(quantization=TURBO_2BIT)]
        lossy = AutotuneSettings(min_interval_s=6 * HOURS, allow_lossy=True)
        assert plan(snaps, settings=lossy, since=1 * HOURS).reason == "waiting_interval"
        assert plan(snaps, settings=lossy, since=7 * HOURS).acts
        assert plan([cold_write_indexes()], settings=settings, since=None).acts

    def test_a_server_too_old_for_a_rung_skips_it(self) -> None:
        decision = plan([cold_write_indexes(server=(1, 15, 5))])
        assert decision.reason == "exhausted"
        assert "turbo_2bit:records:server_too_old" in decision.skipped

    def test_an_unknown_server_version_never_rebuilds(self) -> None:
        assert plan([cold_write_indexes(server=None)]).reason == "exhausted"


def test_ladder_is_ordered_cheapest_first() -> None:
    rebuilds = [spec.rebuilds for spec in LADDER]
    lossy = [spec.lossy for spec in LADDER]
    assert rebuilds == sorted(rebuilds) and lossy == sorted(lossy)
    assert INT8.bits_per_dimension > TURBO_2BIT.bits_per_dimension > TURBO_1BIT.bits_per_dimension


def test_product_quantization_is_never_compared_or_replaced() -> None:
    from app.services.vector_db.models import DenseQuantization, QuantizationType

    pq = cold_write_indexes(quantization=DenseQuantization(QuantizationType.PRODUCT))
    assert plan([pq], settings=AutotuneSettings(allow_lossy=True)).reason == "exhausted"


# A step must shrink the working set: a cold structure is outside it already.


def _cold(**fields: object) -> DenseQuantization:
    return DenseQuantization(QuantizationType.TURBO, memory=MemoryTier.COLD, **fields)  # type: ignore[arg-type]


def _with_graph(snap: LayoutSnapshot, memory: MemoryTier | None) -> LayoutSnapshot:
    return replace(snap, hnsw_memory=memory)


def test_a_cold_quantized_copy_is_not_pinned_by_a_lighter_rung() -> None:
    """Cold TurboQuant 4-bit with a cold graph: 2-bit pinned would add the whole quantized copy to the working set."""
    snap = _with_graph(cold_write_indexes(quantization=_cold(turbo_bits=TurboBits.BITS4)), MemoryTier.COLD)
    decision = plan([snap], settings=AutotuneSettings(allow_lossy=True))
    assert decision.reason == "exhausted"


@pytest.mark.parametrize("bits", [TurboBits.BITS4, TurboBits.BITS2, TurboBits.BITS1])
def test_a_cold_quantized_copy_of_any_depth_counts_as_done(bits: TurboBits) -> None:
    for spec in LADDER[1:]:
        assert rung_done(spec, cold_write_indexes(quantization=_cold(turbo_bits=bits)))


def test_hot_int8_still_moves_to_hot_turbo_2bit() -> None:
    decision = plan([cold_write_indexes(quantization=INT8)])
    assert decision.rung is not None and decision.rung.rung == Rung.TURBO_2BIT
    assert decision.rung.target_quantization == BALANCED_QUANTIZATION and decision.rung.hnsw_memory == MemoryTier.CACHED


def test_a_lighter_copy_keeps_a_cold_graph_cold() -> None:
    decision = plan([_with_graph(cold_write_indexes(quantization=INT8), MemoryTier.COLD)])
    assert decision.rung is not None and decision.rung.rung == Rung.TURBO_2BIT
    assert decision.rung.hnsw_memory == MemoryTier.COLD
    assert decision.rung.target_quantization == BALANCED_QUANTIZATION
    assert LADDER[1].hnsw_memory == MemoryTier.CACHED  # the ladder itself is unchanged
