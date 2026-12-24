"""The budget: which tier fits the memory Qdrant has, which step moves a collection toward it, and every guard."""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.services.vector_db.const.const import WRITE_PATH_PAYLOAD_INDEX_FIELDS
from app.services.vector_db.layout_autotune.model import (
    Decision,
    LayoutSnapshot,
    Rung,
    Tier,
)
from app.services.vector_db.layout_autotune.planner import (
    LOSSY_HINT,
    OVER_BUDGET_HINT,
    QUANTIZE_HINT,
    choose_tier,
    current_tier,
    plan_next_step,
)
from app.services.vector_db.layout_autotune.settings import AutotuneSettings, Mode
from app.services.vector_db.models import (
    DenseQuantization,
    MemoryTier,
    QuantizationType,
    TurboBits,
    VectorDBMemoryReport,
)
from app.services.vector_db.qdrant.memory_sizing import (
    assess_memory,
    collection_footprint,
)

from .fakes import GIB, INT8, TURBO_2BIT, footprint, report, snapshot

HOURS = 3600.0
TURBO2_COLD = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS2, memory=MemoryTier.COLD)
TURBO2_CACHED = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS2, memory=MemoryTier.CACHED)
# The test site's layout: 2-bit codes and graph cold because only VECTOR_QUANTIZATION was set.
SITE = {"quantization": TURBO2_COLD, "hnsw": MemoryTier.COLD}
AT_TIER_1 = {"quantization": TURBO_2BIT, "hnsw": MemoryTier.CACHED}
TURBO_1BIT_PINNED = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS1, memory=MemoryTier.PINNED)


def plan(snapshots, *, rep=None, settings=None, running=None, since=None) -> Decision:
    return plan_next_step(
        report=rep or report(bytes_per_code=384),
        snapshots=snapshots,
        settings=settings or AutotuneSettings(),
        rebuild_running={s.collection: False for s in snapshots} if running is None else running,
        seconds_since_last_rebuild=since,
    )


def site(points: int, budget: int = 4 * GIB, **kwargs: object) -> tuple[list[LayoutSnapshot], object]:
    return [snapshot(**{**AT_TIER_1, **kwargs})], report(collections={"records": points}, bytes_per_code=384,
                                                          budget=budget)


class TestWhenNothingRuns:
    def test_off_does_nothing(self) -> None:
        assert plan([snapshot()], settings=AutotuneSettings(mode=Mode.OFF)).reason == "off"

    def test_an_operator_placed_layout_is_never_overridden(self) -> None:
        decision = plan([snapshot(**SITE)], settings=AutotuneSettings(operator_owned=True))
        assert decision.reason == "operator_owned" and not decision.acts

    @pytest.mark.parametrize("source,budget,limit_set", [("host", 64 * GIB, False), ("configured", None, True)])
    def test_without_a_stated_limit_there_is_no_budget(self, source, budget, limit_set) -> None:
        rep = report(source=source, budget=budget, bytes_per_code=384)
        settings = AutotuneSettings(memory_limit_set=limit_set)
        assert plan([snapshot(**SITE)], rep=rep, settings=settings).reason == "no_budget"

    def test_a_stated_limit_lowered_to_the_hosts_ram_is_still_the_budget(self) -> None:
        """Before 1.20 Qdrant reports the host's RAM; QDRANT_MEMORY_LIMIT above it is lowered to it (labelled host).
        That is still a budget: a store past it must still be moved to a lighter tier."""
        info = _bench_collection(3_000_000)
        rep = assess_memory({"records": info}, configured_limit_bytes=64 * GIB, host_ram_bytes=2400 << 20)
        assert rep.available_source == "host" and rep.available_bytes == 2400 << 20
        assert plan([snapshot(**AT_TIER_1)], rep=rep).reason == "apply"

    def test_a_collection_at_the_tier_that_fits_is_left_alone(self) -> None:
        decision = plan([snapshot(**AT_TIER_1)])
        assert decision.reason == "fits" and decision.tier == Tier.PINNED and not decision.acts


class TestTheSiteLayoutIsFixed:
    def test_cold_codes_and_graph_are_pinned_and_cached_when_they_fit(self) -> None:
        """A quantization env alone left the test site cold; the budget fits, so it is moved into memory."""
        decision = plan([snapshot(**SITE)], settings=AutotuneSettings(quantization_owned=True))
        assert decision.rung is not None and decision.rung.rung == Rung.DENSE_LAYOUT and decision.rung.rebuilds
        assert decision.rung.target_quantization == TURBO_2BIT  # the operator's 2-bit kept, now pinned
        assert decision.rung.hnsw_memory == MemoryTier.CACHED
        assert decision.tier == Tier.PINNED

    def test_a_legacy_copy_without_a_tier_counts_as_cold(self) -> None:
        legacy = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS2)
        assert current_tier(snapshot(quantization=legacy)) is None
        assert plan([snapshot(quantization=legacy)]).rung.target_quantization == TURBO_2BIT

    def test_a_cold_site_that_would_not_fit_pinned_is_not_pinned(self) -> None:
        snaps, rep = site(3_000_000, **SITE)
        decision = plan(snaps, rep=rep)
        assert decision.tier != Tier.PINNED
        assert decision.rung is None or decision.rung.target_quantization.memory != MemoryTier.PINNED


class TestTiersBySize:
    """4 GiB at 1536 dimensions and 2-bit codes: each tier keeps less of the working set as points grow."""

    @pytest.mark.parametrize("points,tier", [
        (1_000_000, Tier.PINNED),
        (3_000_000, Tier.CACHED),
        (5_000_000, Tier.COLD_WRITE_INDEXES),
        (10_000_000, Tier.COLD),
    ])
    def test_the_heaviest_tier_that_fits_is_chosen(self, points, tier) -> None:
        snaps, rep = site(points)
        assert plan(snaps, rep=rep).tier == tier

    def test_past_the_lightest_tier_it_says_so(self) -> None:
        snaps, rep = site(40_000_000)
        decision = plan(snaps, rep=rep)
        assert decision.tier == Tier.COLD and decision.hint == OVER_BUDGET_HINT

    def test_shrinking_goes_pinned_to_cached(self) -> None:
        snaps, rep = site(3_000_000)
        decision = plan(snaps, rep=rep)
        assert decision.rung.target_quantization.memory == MemoryTier.CACHED
        assert decision.rung.hnsw_memory == MemoryTier.CACHED

    def test_the_write_indexes_go_cold_in_place_before_any_rebuild(self) -> None:
        snaps, rep = site(5_000_000)
        decision = plan(snaps, rep=rep, running={"records": True})
        assert decision.rung.rung == Rung.COLD_WRITE_INDEXES and not decision.rung.rebuilds

    def test_the_projection_is_logged_per_million_points(self) -> None:
        snaps, rep = site(1_000_000)
        decision = plan(snaps, rep=rep)
        # 384 codes + 80 graph + 50 sparse + 9 indexes x 33, plus 20 %.
        assert decision.projected_bytes_per_million_points == pytest.approx((384 + 80 + 50 + 9 * 33) * 1.2 * 1_000_000, abs=1)

    def test_a_smaller_tier_names_1bit_as_an_option_but_never_takes_it(self) -> None:
        snaps, rep = site(3_000_000)
        decision = plan(snaps, rep=rep)
        assert decision.hint == LOSSY_HINT
        assert decision.rung.target_quantization.turbo_bits == TurboBits.BITS2


class TestNoRewriteExceedsTheBudget:
    def test_the_rewritten_segment_is_counted(self) -> None:
        """Pinned fits on its own, but not with one segment rebuilt alongside: a single-segment collection
        would hold its codes twice while the rewrite runs."""
        snaps = [snapshot(**SITE)]
        budget = 3_500_000_000
        many = report(collections={"records": 1_000_000}, bytes_per_code=384, budget=budget, segments=50)
        one = report(collections={"records": 1_000_000}, bytes_per_code=384, budget=budget, segments=1)
        assert plan(snaps, rep=many).tier == Tier.PINNED
        assert plan(snaps, rep=one).tier != Tier.PINNED

    @pytest.mark.parametrize("points", [500_000, 1_000_000, 2_000_000, 3_000_000, 5_000_000, 8_000_000])
    @pytest.mark.parametrize("start", [SITE, AT_TIER_1, {"quantization": TURBO2_CACHED, "hnsw": MemoryTier.CACHED}])
    def test_every_planned_rewrite_fits_the_budget(self, points, start) -> None:
        snaps, rep = site(points, **start)
        settings = AutotuneSettings()
        decision = plan(snaps, rep=rep, settings=settings)
        if decision.rung is None or not decision.rung.rebuilds:
            return
        _, projection, over = choose_tier(rep, snaps, settings, rep.available_bytes)
        assert over or projection.need <= rep.available_bytes

    def test_moving_up_needs_slack(self) -> None:
        """A cold collection just under the line is not pinned, so it is not rewritten back and forth."""
        snaps = [snapshot(**SITE)]
        rep = report(collections={"records": 1_000_000}, bytes_per_code=384, budget=3_500_000_000, segments=50)
        assert plan(snaps, rep=rep).tier == Tier.PINNED
        tight = report(collections={"records": 1_000_000}, bytes_per_code=384, budget=3_200_000_000, segments=50)
        assert plan([snapshot(**AT_TIER_1)], rep=tight).tier == Tier.PINNED
        assert plan(snaps, rep=tight).tier != Tier.PINNED


class TestQuantization:
    @pytest.mark.parametrize("memory", [MemoryTier.PINNED, None])
    def test_a_fitting_int8_collection_is_left_alone(self, memory) -> None:
        """Existing int8 collections were rewritten to TurboQuant at the first start, with no memory pressure."""
        int8 = DenseQuantization(QuantizationType.SCALAR, memory=memory)
        rep = report("ok", collections={"records": 200_000}, budget=32 * GIB)
        decision = plan([snapshot(quantization=int8, hnsw=MemoryTier.CACHED)], rep=rep)
        assert not decision.acts and decision.reason == "fits"
        assert "dense_layout:records:left_alone" in decision.skipped

    def test_a_chosen_int8_is_left_alone_too(self) -> None:
        decision = plan([snapshot(quantization=INT8)], rep=report(), settings=AutotuneSettings(quantization_owned=True))
        assert not decision.acts

    def test_an_unquantized_collection_that_does_not_fit_gets_a_hint_not_a_rewrite(self) -> None:
        none = DenseQuantization(QuantizationType.NONE)
        rep = report("insufficient", collections={"records": 5_000_000}, bytes_per_code=6144, budget=4 * GIB)
        decision = plan([snapshot(quantization=none, hnsw=MemoryTier.CACHED)], rep=rep)
        assert decision.rung is None or decision.rung.rung != Rung.DENSE_LAYOUT
        assert decision.hint == QUANTIZE_HINT

    def test_the_opted_in_lossy_step_may_still_requantize_int8(self) -> None:
        rep = report("insufficient", collections={"records": 2_000_000}, budget=4 * GIB)
        decision = plan([snapshot(quantization=INT8, hnsw=MemoryTier.CACHED)], rep=rep,
                        settings=AutotuneSettings(allow_lossy=True))
        assert decision.rung.lossy and decision.rung.target_quantization.turbo_bits == TurboBits.BITS1

    def test_1bit_needs_permission_and_comes_before_caching(self) -> None:
        snaps, rep = site(2_500_000)
        assert plan(snaps, rep=rep).tier == Tier.CACHED
        allowed = plan(snaps, rep=rep, settings=AutotuneSettings(allow_lossy=True))
        assert allowed.tier == Tier.PINNED and allowed.rung.lossy
        assert allowed.rung.target_quantization.turbo_bits == TurboBits.BITS1

    def test_product_quantization_is_left_alone(self) -> None:
        pq = snapshot(quantization=DenseQuantization(QuantizationType.PRODUCT))
        decision = plan([pq])
        assert not decision.acts and "dense_layout:records:left_alone" in decision.skipped

    def test_a_cold_copy_keeps_its_depth(self) -> None:
        snaps, rep = site(10_000_000, quantization=INT8, hnsw=MemoryTier.CACHED)
        decision = plan(snaps, rep=rep, settings=AutotuneSettings())
        assert decision.tier == Tier.COLD
        if decision.rung is not None and decision.rung.rung == Rung.DENSE_LAYOUT:
            assert decision.rung.target_quantization.kind == QuantizationType.SCALAR


class TestGuards:
    def test_a_running_rebuild_blocks_the_next(self) -> None:
        decision = plan([snapshot(**SITE)], running={"records": True})
        assert decision.reason == "rebuild_running" and not decision.acts

    def test_an_unknown_rebuild_state_counts_as_running(self) -> None:
        assert plan([snapshot(**SITE)], running={"records": None}).reason == "rebuild_running"

    def test_rebuilds_are_spaced_by_the_minimum_interval(self) -> None:
        settings = AutotuneSettings(min_interval_s=6 * HOURS)
        assert plan([snapshot(**SITE)], settings=settings, since=1 * HOURS).reason == "waiting_interval"
        assert plan([snapshot(**SITE)], settings=settings, since=7 * HOURS).acts

    @pytest.mark.parametrize("server", [(1, 18, 3), None])
    def test_a_server_without_tiers_is_skipped(self, server) -> None:
        decision = plan([snapshot(server=server, **SITE)])
        assert not decision.acts and "dense_layout:records:server_too_old" in decision.skipped

    def test_the_largest_collection_moves_first(self) -> None:
        rep = report(collections={"records": 1_000_000, "entities": 50_000}, bytes_per_code=384)
        decision = plan([snapshot("records", **SITE), snapshot("entities", **SITE)], rep=rep)
        assert decision.collection == "records"

    def test_the_in_place_step_runs_on_every_collection_before_a_rebuild(self) -> None:
        rep = report(collections={"records": 5_000_000, "entities": 50_000}, bytes_per_code=384, budget=4 * GIB)
        cold = WRITE_PATH_PAYLOAD_INDEX_FIELDS
        snaps = [snapshot("records", cold=cold, **AT_TIER_1), snapshot("entities", **AT_TIER_1)]
        decision = plan(snaps, rep=rep)
        assert decision.rung.rung == Rung.COLD_WRITE_INDEXES and decision.collection == "entities"


def _bench_collection(points: int) -> dict:
    """The 2400 MiB bench's collection: 1536-d 2-bit codes pinned, graph cached, seven keyword indexes, 8 segments."""
    return {
        "points_count": points, "segments_count": 8,
        "config": {
            "params": {"vectors": {"dense": {"size": 1536, "distance": "Cosine", "on_disk": True}}},
            "hnsw_config": {"m": 16, "on_disk": True, "memory": "cached"},
            "quantization_config": {"turbo": {"bits": "bits2", "always_ram": True, "memory": "pinned"}},
        },
        "payload_schema": {name: {"data_type": "keyword", "points": points} for name in (
            "metadata.virtualRecordId", "metadata.orgId", "metadata.blockId", "metadata.contentRev",
            "metadata.embedKey", "connectorIds", "recordGroupIds")},
    }


@pytest.mark.parametrize("points", [450_000, 750_000])
def test_a_small_install_with_a_measured_base_stays_pinned(points: int) -> None:
    """With the 2 GiB constant base, a 2400 MiB Qdrant left the pinned layout at 450k points while it still had
    room (bench: p99 0.63 s against 0.11 s pinned at 750k). Measured, Qdrant held about 150 MiB beyond its heap."""
    info = _bench_collection(points)
    fp = collection_footprint("records", info)
    rep = assess_memory({"records": info}, configured_limit_bytes=2400 << 20, host_ram_bytes=None,
                        process_resident_bytes=fp.quantized_vectors_bytes + fp.payload_index_bytes + (150 << 20))
    decision = plan([snapshot(**AT_TIER_1)], rep=rep)
    assert decision.tier == Tier.PINNED and decision.reason == "fits"


def test_a_measured_base_still_leaves_pinned_before_the_cap() -> None:
    info = _bench_collection(3_000_000)
    fp = collection_footprint("records", info)
    rep = assess_memory({"records": info}, configured_limit_bytes=2400 << 20, host_ram_bytes=None,
                        process_resident_bytes=fp.quantized_vectors_bytes + fp.payload_index_bytes + (150 << 20))
    assert plan([snapshot(**AT_TIER_1)], rep=rep).tier != Tier.PINNED


class TestALighterTierDoesNotWait:
    """After a move to pinned, growth past the budget used to wait out the 6 h rebuild interval while pinned memory
    kept growing toward an out-of-memory kill."""

    def test_a_downgrade_skips_the_interval_and_a_running_rewrite(self) -> None:
        snaps, rep = site(3_000_000)
        settings = AutotuneSettings(min_interval_s=6 * HOURS)
        decision = plan(snaps, rep=rep, settings=settings, since=1 * HOURS, running={"records": True})
        assert decision.reason == "apply" and decision.rung.lighter
        assert decision.rung.target_quantization.memory == MemoryTier.CACHED

    def test_an_upgrade_still_waits(self) -> None:
        settings = AutotuneSettings(min_interval_s=6 * HOURS)
        decision = plan([snapshot(**SITE)], settings=settings, since=1 * HOURS)
        assert decision.reason == "waiting_interval" and not decision.acts


def test_without_qdrant_memory_limit_the_reported_figure_is_not_a_budget() -> None:
    """Qdrant 1.20 without a container limit reports the host's RAM as its own figure."""
    rep = report(source="reported", budget=64 * GIB, bytes_per_code=384)
    decision = plan([snapshot(**SITE)], rep=rep, settings=AutotuneSettings(memory_limit_set=False))
    assert decision.reason == "no_budget" and not decision.acts


def _report_of(*footprints, budget: int = 4 * GIB) -> VectorDBMemoryReport:
    index = sum(fp.index_bytes for fp in footprints)
    return VectorDBMemoryReport(status="insufficient", needed_bytes=index + 2 * GIB, index_bytes=index,
                                base_bytes=2 * GIB, available_bytes=budget, available_source="configured",
                                points=sum(fp.points for fp in footprints), nodes=1, collections=list(footprints))


class TestReviewedProjection:
    def test_the_lossy_opt_in_requantizes_an_unquantized_collection(self) -> None:
        """The docs promise the opted-in 1-bit step for an unquantized collection too."""
        rep = report("insufficient", collections={"records": 2_000_000}, bytes_per_code=6144, budget=4 * GIB)
        decision = plan([snapshot(quantization=None, hnsw=MemoryTier.CACHED)], rep=rep,
                        settings=AutotuneSettings(allow_lossy=True))
        assert decision.rung.lossy and decision.rung.target_quantization.turbo_bits == TurboBits.BITS1

    def test_float16_originals_make_twice_the_1bit_codes_of_their_bytes(self) -> None:
        rep = report("insufficient", collections={"records": 1_000_000}, bytes_per_code=3072, budget=4 * GIB)
        none = DenseQuantization(QuantizationType.NONE)
        lossy = AutotuneSettings(allow_lossy=True)
        f32 = plan([snapshot(quantization=none, hnsw=MemoryTier.CACHED)], rep=rep, settings=lossy)
        f16 = plan([replace(snapshot(quantization=none, hnsw=MemoryTier.CACHED), original_bits_per_dimension=16.0)],
                   rep=rep, settings=lossy)
        # 3072 bytes a point: 768 float32 or 1536 float16 dimensions, so 96 or 192 bytes of 1-bit codes.
        assert f16.projected_bytes_per_million_points - f32.projected_bytes_per_million_points == \
            pytest.approx(96 * 1.2 * 1_000_000, abs=2)

    def test_the_lossy_projection_counts_a_collection_it_cannot_requantize(self) -> None:
        """2.5M 2-bit points plus 1M already 1-bit: the 1-bit collection's memory is still there."""
        rep = _report_of(footprint("a", 2_500_000, bytes_per_code=384), footprint("b", 1_000_000, bytes_per_code=192))
        snaps = [snapshot("a", **AT_TIER_1), snapshot("b", quantization=TURBO_1BIT_PINNED, hnsw=MemoryTier.CACHED)]
        settings = AutotuneSettings(allow_lossy=True)
        candidate, projection, _ = choose_tier(rep, snaps, settings, rep.available_bytes)
        assert not (candidate.tier == Tier.PINNED and candidate.lossy)
        assert projection.need <= rep.available_bytes

    def test_the_budget_is_one_nodes_share(self) -> None:
        """Sharded across two nodes, each holds half: the planner must not demote what the report calls fitting."""
        full = footprint("records", 3_000_000, bytes_per_code=384)
        snaps = [snapshot(**AT_TIER_1)]
        assert plan(snaps, rep=_report_of(full)).tier != Tier.PINNED
        assert plan(snaps, rep=_report_of(replace(full, node_share=0.5))).tier == Tier.PINNED

    def test_write_indexes_of_a_collection_left_alone_are_not_cooled(self) -> None:
        rep = report("insufficient", collections={"records": 20_000_000}, budget=4 * GIB)
        decision = plan([snapshot(quantization=INT8, hnsw=MemoryTier.CACHED)], rep=rep)
        assert decision.rung is None or decision.rung.rung != Rung.COLD_WRITE_INDEXES

    def test_a_move_that_frees_memory_goes_before_one_that_adds_it(self) -> None:
        """The cached tier: the larger collection is cold (warming adds memory), the smaller pinned (freeing it).
        Warming first would run while the other still held what the projection counts as released."""
        rep = report(collections={"records": 2_000_000, "entities": 1_000_000}, bytes_per_code=384, budget=4 * GIB)
        snaps = [snapshot("records", **SITE), snapshot("entities", **AT_TIER_1)]
        decision = plan(snaps, rep=rep)
        assert decision.tier == Tier.CACHED
        assert decision.collection == "entities" and decision.rung.lighter

    def test_a_1bit_step_on_a_pinned_copy_frees_memory_before_a_cold_one_is_warmed(self) -> None:
        """Both 4-bit with the lossy opt-in: the larger is cold, the smaller pinned. The tier counts both at 1 bit pinned,
        so warming the larger while the smaller still held 4 bits would run over the budget."""
        turbo4 = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS4)
        rep = _report_of(footprint("a", 2_000_000, bytes_per_code=768), footprint("b", 1_500_000, bytes_per_code=768),
                         budget=5_500_000_000)
        snaps = [snapshot("a", quantization=replace(turbo4, memory=MemoryTier.COLD), hnsw=MemoryTier.COLD),
                 snapshot("b", quantization=replace(turbo4, memory=MemoryTier.PINNED), hnsw=MemoryTier.CACHED)]
        lossy = AutotuneSettings(allow_lossy=True)
        decision = plan(snaps, rep=rep, settings=lossy)
        assert decision.tier == Tier.PINNED and decision.rung.lossy
        assert decision.collection == "b" and decision.rung.lighter
        # Once b is at 1 bit and its rewrite still runs, warming a waits for it.
        rep = _report_of(footprint("a", 2_000_000, bytes_per_code=768), footprint("b", 1_500_000, bytes_per_code=192),
                         budget=5_500_000_000)
        snaps[1] = snapshot("b", quantization=TURBO_1BIT_PINNED, hnsw=MemoryTier.CACHED)
        waiting = plan(snaps, rep=rep, settings=lossy, running={"a": False, "b": True})
        assert waiting.reason == "rebuild_running" and waiting.collection == "a"
