"""Builders shared by the layout autotune tests."""

from __future__ import annotations

from app.services.vector_db.const.const import (
    PAYLOAD_KEYWORD_INDEXES,
    WRITE_PATH_PAYLOAD_INDEX_FIELDS,
)
from app.services.vector_db.layout_autotune.model import LayoutSnapshot
from app.services.vector_db.models import (
    BinaryEncoding,
    CollectionMemoryFootprint,
    DenseQuantization,
    MemoryTier,
    QuantizationType,
    TurboBits,
    VectorDBMemoryReport,
)

ALL_INDEXED = frozenset(name for name, _ in PAYLOAD_KEYWORD_INDEXES)
INT8 = DenseQuantization(QuantizationType.SCALAR)
BINARY_1BIT = DenseQuantization(QuantizationType.BINARY, binary_encoding=BinaryEncoding.ONE_BIT, memory=MemoryTier.PINNED)
TURBO_2BIT = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS2, memory=MemoryTier.PINNED)
TURBO_1BIT = DenseQuantization(QuantizationType.TURBO, turbo_bits=TurboBits.BITS1, memory=MemoryTier.PINNED)


def snapshot(
    name: str = "records",
    *,
    quantization: DenseQuantization | None = INT8,
    cold: frozenset[str] = frozenset(),
    indexed: frozenset[str] = ALL_INDEXED,
    server: tuple[int, int, int] | None = (1, 20, 2),
    hnsw: MemoryTier | None = None,
) -> LayoutSnapshot:
    return LayoutSnapshot(collection=name, points=1_000_000, quantization=quantization, hnsw_memory=hnsw,
                          indexed_payload_fields=indexed, cold_payload_indexes=cold, server_version=server)


def cold_write_indexes(name: str = "records", **kwargs: object) -> LayoutSnapshot:
    return snapshot(name, cold=WRITE_PATH_PAYLOAD_INDEX_FIELDS, **kwargs)  # type: ignore[arg-type]


GIB = 1 << 30


def footprint(
    name: str = "records", points: int = 1_000_000, *, bytes_per_code: int = 1540, segments: int = 10,
    write_indexes: int = 5, search_indexes: int = 4,
) -> CollectionMemoryFootprint:
    """A 1536-dimension collection with the measured per-point figures (int8 codes unless told otherwise)."""
    return CollectionMemoryFootprint(
        name=name, points=points, quantization="scalar", always_ram=False,
        quantized_vectors_bytes=points * bytes_per_code, hnsw_bytes=points * 80, sparse_index_bytes=points * 50,
        payload_index_bytes=points * 33 * (write_indexes + search_indexes),
        write_path_payload_index_bytes=points * 33 * write_indexes, segments=segments,
    )


def report(
    status: str = "insufficient",
    collections: dict[str, int] | None = None,
    *,
    budget: int | None = 6 * GIB,
    source: str = "configured",
    bytes_per_code: int = 1540,
    segments: int = 10,
) -> VectorDBMemoryReport:
    """``collections`` maps a name to its point count."""
    points = collections or {"records": 1_000_000}
    footprints = [footprint(name, n, bytes_per_code=bytes_per_code, segments=segments) for name, n in points.items()]
    index = sum(fp.index_bytes for fp in footprints)
    return VectorDBMemoryReport(status=status, needed_bytes=index + 2 * GIB, index_bytes=index, base_bytes=2 * GIB,
                                available_bytes=budget, available_source=source, points=sum(points.values()),
                                nodes=1, collections=footprints)
