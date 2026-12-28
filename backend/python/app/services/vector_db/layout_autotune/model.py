"""The autotuner's vocabulary: what a collection's layout is, which steps exist, and what was decided."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from app.services.vector_db.models import (
    DenseQuantization,
    MemoryTier,
    QuantizationType,
    TurboBits,
)

ServerVersion = tuple[int, int, int]


@dataclass(frozen=True)
class LayoutSnapshot:
    """The parts of one collection's layout the ladder reads."""

    collection: str
    points: int
    quantization: DenseQuantization | None
    hnsw_memory: MemoryTier | None
    indexed_payload_fields: frozenset[str]
    cold_payload_indexes: frozenset[str]
    server_version: ServerVersion | None
    # Bits a dimension of the full-precision vectors takes: what an unquantized collection's copy is sized from.
    original_bits_per_dimension: float = 32.0


class Rung(Enum):
    """A step the autotuner can take on one collection."""

    COLD_WRITE_INDEXES = "cold_write_indexes"  # in place, seconds
    DENSE_LAYOUT = "dense_layout"  # the quantized copy's placement and depth and the graph's placement: a rebuild


class Tier(Enum):
    """The placements the memory budget picks from, most memory first. Each keeps a smaller part of the search
    working set in RAM; what it drops is read from disk instead (slower, never killed)."""

    PINNED = "codes_pinned"  # quantized copy pinned, graph cached: the recommended layout
    CACHED = "codes_cached"  # quantized copy and graph cached: evictable, so it cannot outgrow the limit
    COLD_WRITE_INDEXES = "write_indexes_cold"  # as cached, and the write-path payload indexes cold
    COLD = "all_cold"  # quantized copy, graph and write-path payload indexes cold


@dataclass(frozen=True)
class RungSpec:
    """What a rung changes and what it costs, so the planner treats every rung alike."""

    rung: Rung
    min_server: ServerVersion
    rebuilds: bool
    lossy: bool
    target_quantization: DenseQuantization | None = None
    hnsw_memory: MemoryTier | None = None
    # Moves the copy to a lighter tier: memory is growing past the budget, so it neither waits for the rebuild
    # interval nor takes the interval's claim.
    lighter: bool = False


@dataclass(frozen=True)
class Decision:
    """The planner's answer: a rung to apply to a collection, or None with the reason nothing runs."""

    reason: str
    rung: RungSpec | None = None
    collection: str | None = None
    skipped: tuple[str, ...] = field(default_factory=tuple)
    tier: Tier | None = None
    # What the chosen tier keeps in RAM per million points, headroom included.
    projected_bytes_per_million_points: int | None = None
    hint: str | None = None

    @property
    def acts(self) -> bool:
        return self.rung is not None


# Quantizations whose copy and graph the autotuner places. An int8 or unquantized collection was created that way on
# purpose or by an older release; rewriting it to another quantization changes recall, so it is left as it is.
PLACEABLE_QUANTIZATION = (QuantizationType.TURBO, QuantizationType.BINARY)

# The balanced layout: TurboQuant 2-bit pinned and the graph cached. On 20k real 1536-dim staging vectors it
# kept recall@10 at or above int8 (0.947 at oversampling 2) at a quarter of int8's bytes per point.
BALANCED_QUANTIZATION = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS2, memory=MemoryTier.PINNED)
BALANCED_HNSW_MEMORY = MemoryTier.CACHED
