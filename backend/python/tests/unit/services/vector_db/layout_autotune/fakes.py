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
) -> LayoutSnapshot:
    return LayoutSnapshot(collection=name, points=1_000_000, quantization=quantization, hnsw_memory=None,
                          indexed_payload_fields=indexed, cold_payload_indexes=cold, server_version=server)


def cold_write_indexes(name: str = "records", **kwargs: object) -> LayoutSnapshot:
    return snapshot(name, cold=WRITE_PATH_PAYLOAD_INDEX_FIELDS, **kwargs)  # type: ignore[arg-type]


def report(status: str = "insufficient", collections: dict[str, int] | None = None) -> VectorDBMemoryReport:
    sizes = collections or {"records": 10 << 30}
    footprints = [
        CollectionMemoryFootprint(name=name, points=1, quantization="scalar", always_ram=False,
                                  quantized_vectors_bytes=size, hnsw_bytes=0, sparse_index_bytes=0,
                                  payload_index_bytes=0)
        for name, size in sizes.items()
    ]
    return VectorDBMemoryReport(status=status, needed_bytes=12 << 30, index_bytes=10 << 30, base_bytes=2 << 30,
                                available_bytes=6 << 30, available_source="configured", points=1, nodes=1,
                                collections=footprints)
