"""Which layout step to take next: a pure function of what was measured, so every rule is testable alone.

Design: docs/deployment/vector-storage-autotune.md.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from app.services.vector_db.const.const import WRITE_PATH_PAYLOAD_INDEX_FIELDS
from app.services.vector_db.layout_autotune.model import (
    BALANCED_HNSW_MEMORY,
    BALANCED_QUANTIZATION,
    Decision,
    LayoutSnapshot,
    Rung,
    RungSpec,
)
from app.services.vector_db.layout_autotune.settings import AutotuneSettings, Mode
from app.services.vector_db.models import (
    DenseQuantization,
    MemoryTier,
    QuantizationType,
    TurboBits,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

# Cheapest first. TurboQuant 2-bit kept recall@10 at or above int8 on real 1536-dim vectors; 1-bit cost about
# two points, so it is lossy and runs only when allowed.
LADDER: tuple[RungSpec, ...] = (
    RungSpec(Rung.COLD_WRITE_INDEXES, min_server=(1, 11, 0), rebuilds=False, lossy=False),
    RungSpec(
        Rung.TURBO_2BIT, min_server=(1, 19, 0), rebuilds=True, lossy=False,
        target_quantization=BALANCED_QUANTIZATION, hnsw_memory=BALANCED_HNSW_MEMORY,
    ),
    RungSpec(
        Rung.TURBO_1BIT, min_server=(1, 19, 0), rebuilds=True, lossy=True,
        target_quantization=DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS1,
                                              memory=MemoryTier.PINNED),
        hnsw_memory=MemoryTier.CACHED,
    ),
)

STATUS_INSUFFICIENT = "insufficient"


def rung_done(spec: RungSpec, snapshot: LayoutSnapshot) -> bool:
    """Whether ``snapshot`` already has what ``spec`` would give it, or something lighter."""
    if spec.rung == Rung.COLD_WRITE_INDEXES:
        return (WRITE_PATH_PAYLOAD_INDEX_FIELDS & snapshot.indexed_payload_fields) <= snapshot.cold_payload_indexes
    target = spec.target_quantization
    current = snapshot.quantization
    if target is None or current is None:
        # No quantization at all is the heaviest layout; one of the store's own choosing is left alone.
        return target is None
    if current.kind == QuantizationType.PRODUCT:
        # Its size depends on a compression ratio this model does not carry (x32 is lighter than 2-bit), so
        # it is never compared and never replaced.
        return True
    return _resident_bits(current) <= _resident_bits(target)


def _resident_bits(quantization: DenseQuantization) -> float:
    """Bits per dimension the quantized copy keeps in memory. A cold copy is read from disk by choice and is not in
    the working set at all, so a pinned copy of any depth would be heavier, not lighter."""
    return 0.0 if quantization.memory == MemoryTier.COLD else quantization.bits_per_dimension


def _keeping_cold(spec: RungSpec, snapshot: LayoutSnapshot) -> RungSpec:
    """``spec`` as applied to ``snapshot``: a graph the operator or an earlier step put cold stays cold, because moving
    it into memory would add to the working set this rung is meant to shrink."""
    if spec.hnsw_memory is not None and snapshot.hnsw_memory == MemoryTier.COLD:
        return replace(spec, hnsw_memory=MemoryTier.COLD)
    return spec


def plan_next_step(
    *,
    status: str,
    snapshots: Sequence[LayoutSnapshot],
    settings: AutotuneSettings,
    rebuild_running: Mapping[str, bool | None],
    seconds_since_last_rebuild: float | None,
) -> Decision:
    """The one step to take now, or why none.

    ``snapshots`` are the collections largest first. Every collection gets a rung before any gets the next, so
    the cheap, in-place rung runs everywhere before the first rebuild. Rebuilds are serialised across
    collections, since they share the disk.
    """
    if settings.mode == Mode.OFF:
        return Decision("off")
    if status != STATUS_INSUFFICIENT:
        return Decision("fits")
    if settings.operator_owned:
        return Decision("operator_owned")

    skipped: list[str] = []
    for spec in LADDER:
        if spec.lossy and not settings.allow_lossy:
            skipped.append(f"{spec.rung.value}:lossy_not_allowed")
            continue
        for snapshot in snapshots:
            if rung_done(spec, snapshot):
                continue
            if snapshot.server_version is None or snapshot.server_version < spec.min_server:
                skipped.append(f"{spec.rung.value}:{snapshot.collection}:server_too_old")
                continue
            if spec.rebuilds:
                if any(running is not False for running in rebuild_running.values()):
                    return Decision("rebuild_running", collection=snapshot.collection, skipped=tuple(skipped))
                if seconds_since_last_rebuild is not None and seconds_since_last_rebuild < settings.min_interval_s:
                    return Decision("waiting_interval", collection=snapshot.collection, skipped=tuple(skipped))
            return Decision("apply", rung=_keeping_cold(spec, snapshot), collection=snapshot.collection,
                            skipped=tuple(skipped))
    return Decision("exhausted", skipped=tuple(skipped))
