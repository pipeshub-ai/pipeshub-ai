"""Which layout step to take next: a pure function of what was measured, so every rule is testable alone.

The budget is the memory Qdrant has (``QDRANT_MEMORY_LIMIT``, or the container limit Qdrant 1.20 reports). The
planner picks the heaviest ``Tier`` whose part of the working set fits it, then moves one collection one step
toward that tier. Design: docs/deployment/vector-storage-autotune.md.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from app.services.vector_db.const.const import WRITE_PATH_PAYLOAD_INDEX_FIELDS
from app.services.vector_db.layout_autotune.model import (
    PLACEABLE_QUANTIZATION,
    Decision,
    LayoutSnapshot,
    Rung,
    RungSpec,
    Tier,
)
from app.services.vector_db.layout_autotune.settings import AutotuneSettings, Mode
from app.services.vector_db.models import (
    CollectionMemoryFootprint,
    DenseQuantization,
    MemoryTier,
    QuantizationType,
    TurboBits,
    VectorDBMemoryReport,
)
from app.services.vector_db.qdrant.memory_sizing import (
    HEADROOM,
    STATUS_INSUFFICIENT,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

TIERS = (Tier.PINNED, Tier.CACHED, Tier.COLD_WRITE_INDEXES, Tier.COLD)
# (quantized copy, graph) per tier.
PLACEMENT: dict[Tier, tuple[MemoryTier, MemoryTier]] = {
    Tier.PINNED: (MemoryTier.PINNED, MemoryTier.CACHED),
    Tier.CACHED: (MemoryTier.CACHED, MemoryTier.CACHED),
    Tier.COLD_WRITE_INDEXES: (MemoryTier.CACHED, MemoryTier.CACHED),
    Tier.COLD: (MemoryTier.COLD, MemoryTier.COLD),
}
# Moving to a heavier tier than a collection has needs this much slack, so a store near the line is not rewritten
# back and forth (each move rewrites every segment).
UPGRADE_MARGIN = 1.1
# Memory tiers on the quantized copy and the graph.
TIERS_SINCE = (1, 19, 0)
WRITE_INDEX_TIER_SINCE = (1, 11, 0)
TURBO_1BIT = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS1, memory=MemoryTier.PINNED)
_HOT = (MemoryTier.PINNED, MemoryTier.CACHED)
LOSSY_HINT = ("1-bit codes (VECTOR_TURBO_BITS=1) would halve the 2-bit copy for about 2 points of recall@10; "
              "never applied automatically")
OVER_BUDGET_HINT = "raise QDRANT_MEMORY_LIMIT, or shard the collection across nodes"
QUANTIZE_HINT = ("an int8 or unquantized collection does not fit: set VECTOR_QUANTIZATION=turbo and VECTOR_TURBO_BITS=2 "
                 "with VECTOR_STORAGE_RECONCILE_ENABLED=true to requantize it; never done automatically")


@dataclass(frozen=True)
class _Candidate:
    tier: Tier
    lossy: bool = False


def target_quantization(
    current: DenseQuantization | None, settings: AutotuneSettings, *, lossy: bool = False
) -> DenseQuantization | None:
    """The quantization a collection keeps (its memory set by the tier), or None to leave the collection alone.

    Only placement changes. The one requantization is the opted-in lossy step to 1-bit TurboQuant.
    """
    current = current or DenseQuantization(QuantizationType.NONE)
    if current.kind == QuantizationType.PRODUCT:
        # Product quantization's size depends on a ratio this model does not compare.
        return None
    if lossy:
        if settings.quantization_owned or current.bits_per_dimension <= TURBO_1BIT.bits_per_dimension:
            return None
        return TURBO_1BIT
    return current if current.kind in PLACEABLE_QUANTIZATION else None


def current_tier(snapshot: LayoutSnapshot) -> Tier | None:
    """The tier ``snapshot`` is at, or None when its placement is none of them (for example a legacy cold copy)."""
    codes = snapshot.quantization.memory if snapshot.quantization is not None else None
    graph = snapshot.hnsw_memory
    if codes == MemoryTier.PINNED and graph in _HOT:
        return Tier.PINNED
    if codes == MemoryTier.CACHED and graph in _HOT:
        return Tier.COLD_WRITE_INDEXES if _write_indexes_cold(snapshot) else Tier.CACHED
    if codes == MemoryTier.COLD and graph == MemoryTier.COLD and _write_indexes_cold(snapshot):
        return Tier.COLD
    return None


def _write_indexes_cold(snapshot: LayoutSnapshot) -> bool:
    return (WRITE_PATH_PAYLOAD_INDEX_FIELDS & snapshot.indexed_payload_fields) <= snapshot.cold_payload_indexes


_CODES_RANK = {MemoryTier.PINNED: 0, MemoryTier.CACHED: 1, MemoryTier.COLD: 2}


def _codes_rank(snapshot: LayoutSnapshot) -> int:
    """How much memory the copy holds now, heaviest first; one without a placement (unquantized) is cold."""
    memory = snapshot.quantization.memory if snapshot.quantization is not None else None
    return _CODES_RANK.get(memory, _CODES_RANK[MemoryTier.COLD])  # type: ignore[arg-type]


def _rank(tier: Tier | None) -> int:
    return TIERS.index(tier) if tier is not None else len(TIERS) - 1


def _dense_done(snapshot: LayoutSnapshot, tier: Tier, target: DenseQuantization) -> bool:
    codes, graph = PLACEMENT[tier]
    current = snapshot.quantization
    if current is None or current.memory != codes:
        return False
    if graph == MemoryTier.CACHED and snapshot.hnsw_memory not in _HOT:
        return False
    if graph == MemoryTier.COLD and snapshot.hnsw_memory != MemoryTier.COLD:
        return False
    # A cold copy costs no memory, so its depth is left as it is.
    return codes == MemoryTier.COLD or (current.kind, current.encoding) == (target.kind, target.encoding)


def moves_lighter(snapshot: LayoutSnapshot, codes: MemoryTier, target: DenseQuantization | None) -> bool:
    """Whether placing the copy at ``codes`` and ``target``'s depth holds less of it in memory than ``snapshot`` does."""
    rank, now = _CODES_RANK[codes], _codes_rank(snapshot)
    if rank != now:
        return rank > now
    # Same placement at fewer bits: the opted-in 1-bit step on a pinned copy frees memory too.
    current = snapshot.quantization
    return target is not None and current is not None and target.bits_per_dimension < current.bits_per_dimension


def _codes_bytes(fp: CollectionMemoryFootprint, snapshot: LayoutSnapshot, target: DenseQuantization) -> int:
    current = snapshot.quantization
    unquantized = current is None or current.kind == QuantizationType.NONE
    # An unquantized collection's "copy" is its full-precision vectors, float16 or float32.
    current_bits = snapshot.original_bits_per_dimension if unquantized else current.bits_per_dimension  # type: ignore[union-attr]
    return int(fp.quantized_vectors_bytes * target.bits_per_dimension / current_bits) if current_bits else 0


def must_fit(fp: CollectionMemoryFootprint, tier: Tier, codes_bytes: int) -> int:
    """What ``tier`` keeps in RAM for one collection: what has to fit the budget for search to stay as fast as
    the tier promises. A cached copy is preloaded but evictable, so it is not part of it."""
    search_indexes = fp.payload_index_bytes - fp.write_path_payload_index_bytes
    if tier == Tier.PINNED:
        return codes_bytes + fp.hnsw_bytes + fp.sparse_index_bytes + fp.payload_index_bytes
    if tier == Tier.CACHED:
        return fp.hnsw_bytes + fp.sparse_index_bytes + fp.payload_index_bytes
    if tier == Tier.COLD_WRITE_INDEXES:
        return fp.hnsw_bytes + fp.sparse_index_bytes + search_indexes
    return search_indexes


@dataclass(frozen=True)
class _Projection:
    need: int  # bytes the budget must hold, headroom, base and one rewritten segment included
    per_million: int
    targets: dict[str, DenseQuantization]


def _project(
    candidate: _Candidate,
    report: VectorDBMemoryReport,
    snapshots: Sequence[LayoutSnapshot],
    settings: AutotuneSettings,
    base_swing_bytes: int = 0,
) -> _Projection | None:
    footprints = {fp.name: fp for fp in report.collections}
    held = 0
    temp_segment = 0
    segment = 0
    points = 0
    targets: dict[str, DenseQuantization] = {}
    requantized = False
    for snapshot in snapshots:
        fp = footprints.get(snapshot.collection)
        if fp is None:
            continue
        # The footprint is the whole collection; the budget is one node's, which holds node_share of it.
        points += int(fp.points * fp.node_share)
        lossy = target_quantization(snapshot.quantization, settings, lossy=True) if candidate.lossy else None
        # One the lossy step cannot requantize (already 1-bit, say) is still placed for the tier, or left alone.
        target = lossy or target_quantization(snapshot.quantization, settings)
        requantized = requantized or lossy is not None
        if target is None:
            # Left alone: it keeps what it holds now.
            held += int(fp.index_bytes * fp.node_share)
            continue
        targets[snapshot.collection] = target
        size = must_fit(fp, candidate.tier, _codes_bytes(fp, snapshot, target))
        held += int(size * fp.node_share)
        # A segment is the same size on any node, so these are not scaled.
        segment = max(segment, size // max(fp.segments, 1))
        if not _dense_done(snapshot, candidate.tier, target):
            # While a segment is rewritten its old and new copies both exist.
            temp_segment = max(temp_segment, size // max(fp.segments, 1))
    if candidate.lossy and not requantized:
        return None
    need = int(held * HEADROOM) + report.base_bytes + temp_segment
    if candidate.tier == Tier.PINNED:
        # The low-water base leaves out optimizer memory that is really in use at times. Pinned memory cannot be given
        # back, so keeping it pinned also needs the base's recent swing, up to one segment's worth.
        need += min(base_swing_bytes, segment)
    per_million = int(held * HEADROOM * 1_000_000 / points) if points else 0
    return _Projection(need=need, per_million=per_million, targets=targets)


def choose_tier(
    report: VectorDBMemoryReport, snapshots: Sequence[LayoutSnapshot], settings: AutotuneSettings, budget: int,
    base_swing_bytes: int = 0,
) -> tuple[_Candidate, _Projection, bool]:
    """The heaviest tier that fits ``budget`` (and whether none did: then the lightest)."""
    candidates = [_Candidate(Tier.PINNED)]
    if settings.allow_lossy:
        candidates.append(_Candidate(Tier.PINNED, lossy=True))
    candidates += [_Candidate(t) for t in TIERS[1:]]
    now = max((_rank(current_tier(s)) for s in snapshots), default=len(TIERS) - 1)
    projection = None
    for candidate in candidates:
        projection = _project(candidate, report, snapshots, settings, base_swing_bytes)
        if projection is None:
            continue
        margin = UPGRADE_MARGIN if _rank(candidate.tier) < now else 1.0
        if projection.need * margin <= budget:
            return candidate, projection, False
    return candidates[-1], projection, True  # type: ignore[return-value]


def plan_next_step(
    *,
    report: VectorDBMemoryReport,
    snapshots: Sequence[LayoutSnapshot],
    settings: AutotuneSettings,
    rebuild_running: Mapping[str, bool | None],
    seconds_since_last_rebuild: float | None,
    base_swing_bytes: int = 0,
) -> Decision:
    """The one step to take now, or why none.

    ``report.base_bytes`` is the low-water base; ``base_swing_bytes`` is how far the measured base rose above it.

    ``snapshots`` are the collections largest first. The in-place step runs on every collection before the first
    rebuild, and rebuilds are serialised across collections, since they share the disk.
    """
    if settings.mode == Mode.OFF:
        return Decision("off")
    if settings.operator_owned:
        return Decision("operator_owned")
    if not settings.memory_limit_set or not report.available_bytes:
        # Without QDRANT_MEMORY_LIMIT, Qdrant's own figure is not a budget: Qdrant may be capped well below it, and from
        # 1.20 it reports the host's RAM when it runs without a container limit. With the limit set, the report's
        # figure is that limit, or the lower RAM Qdrant reports (labelled host before 1.20): a real ceiling either way.
        return Decision("no_budget")

    candidate, projection, over = choose_tier(report, snapshots, settings, report.available_bytes, base_swing_bytes)
    tier = candidate.tier
    unplaceable = any(s.quantization is None or s.quantization.kind in (QuantizationType.SCALAR, QuantizationType.NONE)
                      for s in snapshots)
    if unplaceable and (over or report.status == STATUS_INSUFFICIENT):
        hint = QUANTIZE_HINT
    elif over:
        hint = OVER_BUDGET_HINT
    else:
        hint = LOSSY_HINT if tier != Tier.PINNED and not candidate.lossy else None

    def decision(reason: str, **kwargs: object) -> Decision:
        return Decision(reason, tier=tier, projected_bytes_per_million_points=projection.per_million, hint=hint,
                        **kwargs)  # type: ignore[arg-type]

    skipped: list[str] = []
    if tier in (Tier.COLD_WRITE_INDEXES, Tier.COLD):
        for snapshot in snapshots:
            # One left alone keeps its whole layout: the projection counted it as it is.
            if snapshot.collection not in projection.targets or _write_indexes_cold(snapshot):
                continue
            if snapshot.server_version is None or snapshot.server_version < WRITE_INDEX_TIER_SINCE:
                skipped.append(f"{Rung.COLD_WRITE_INDEXES.value}:{snapshot.collection}:server_too_old")
                continue
            spec = RungSpec(Rung.COLD_WRITE_INDEXES, min_server=WRITE_INDEX_TIER_SINCE, rebuilds=False, lossy=False)
            return decision("apply", rung=spec, collection=snapshot.collection, skipped=tuple(skipped))

    codes, graph = PLACEMENT[tier]
    # Moves that free memory first: one that adds memory then waits for their rebuilds (rebuild_running below), so it
    # never runs while another collection still holds what the projection counts as released.
    for snapshot in sorted(snapshots, key=lambda s: not moves_lighter(s, codes, projection.targets.get(s.collection))):
        target = projection.targets.get(snapshot.collection)
        if target is None:
            skipped.append(f"{Rung.DENSE_LAYOUT.value}:{snapshot.collection}:left_alone")
            continue
        if _dense_done(snapshot, tier, target):
            continue
        if snapshot.server_version is None or snapshot.server_version < TIERS_SINCE:
            skipped.append(f"{Rung.DENSE_LAYOUT.value}:{snapshot.collection}:server_too_old")
            continue
        # A move toward less pinned memory is never held back: pinned memory keeps growing with the points, and a
        # rewrite already queued is re-targeted by Qdrant to the newest config. One that is itself this move is done.
        lighter = moves_lighter(snapshot, codes, target)
        if not lighter:
            if any(running is not False for running in rebuild_running.values()):
                return decision("rebuild_running", collection=snapshot.collection, skipped=tuple(skipped))
            if seconds_since_last_rebuild is not None and seconds_since_last_rebuild < settings.min_interval_s:
                return decision("waiting_interval", collection=snapshot.collection, skipped=tuple(skipped))
        spec = RungSpec(Rung.DENSE_LAYOUT, min_server=TIERS_SINCE, rebuilds=True, lossy=candidate.lossy,
                        target_quantization=replace(target, memory=codes), hnsw_memory=graph, lighter=lighter)
        return decision("apply", rung=spec, collection=snapshot.collection, skipped=tuple(skipped))
    return decision("exhausted" if over else "fits", skipped=tuple(skipped))
