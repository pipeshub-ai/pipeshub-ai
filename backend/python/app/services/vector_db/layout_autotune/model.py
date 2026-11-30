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


class Rung(Enum):
    """A step on the ladder, cheapest first."""

    COLD_WRITE_INDEXES = "cold_write_indexes"
    TURBO_2BIT = "turbo_2bit"
    TURBO_1BIT = "turbo_1bit"


@dataclass(frozen=True)
class RungSpec:
    """What a rung changes and what it costs, so the planner treats every rung alike."""

    rung: Rung
    min_server: ServerVersion
    rebuilds: bool
    lossy: bool
    target_quantization: DenseQuantization | None = None
    hnsw_memory: MemoryTier | None = None


@dataclass(frozen=True)
class Decision:
    """The planner's answer: a rung to apply to a collection, or None with the reason nothing runs."""

    reason: str
    rung: RungSpec | None = None
    collection: str | None = None
    skipped: tuple[str, ...] = field(default_factory=tuple)

    @property
    def acts(self) -> bool:
        return self.rung is not None


# The balanced layout: TurboQuant 2-bit pinned and the graph cached. On 20k real 1536-dim staging vectors it
# kept recall@10 at or above int8 (0.947 at oversampling 2) at a quarter of int8's bytes per point.
BALANCED_QUANTIZATION = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS2, memory=MemoryTier.PINNED)
BALANCED_HNSW_MEMORY = MemoryTier.CACHED
