"""Estimate how much memory Qdrant needs to keep search fast, and compare it
with what Qdrant has.

PipesHub keeps every bulk Qdrant structure memory-mapped (see
``CollectionConfig``), so running short of memory does not fail; it slows
search. Every query walks the quantized vectors, the HNSW graph, the
sparse index and the payload index of the filtered fields. When those do not fit
in the page cache that Qdrant's memory limit leaves after its own process
memory, each new query reads them back from disk, and concurrent queries queue
on that disk. The full-precision vectors are not in this working set: a query
reads only the few it rescores.

Qdrant 1.19+ memory tiers say how each structure is held. ``pinned`` and
``cached`` keep it in that set (full-precision vectors included, when cached).
A ``cold`` quantized copy or graph is still walked by every query, only from
disk, so it is counted all the same and named in ``cold_hot_path``: the report
then says the layout is wrong (``layout_cold``) rather than that it fits. A
structure without a tier follows Qdrant's legacy mapping: the quantized copy
inherits the full vectors' placement unless ``always_ram``, and an ``on_disk``
graph is cold. Cold payload indexes and cold originals stay outside the set,
since no search needs them in memory. Full-precision vectors take the bytes of
the collection's datatype: 2 per dimension for float16, else 4.

The per-point figures below were measured on Qdrant 1.20 collections of 3.7M
and 5.3M points (1536 dimensions, TurboQuant 2-bit, HNSW m=16, keyword payload
indexes, ``GET /collections/{name}/memory``). The quantized copy is
``dimensions x bits / 8`` bytes a point. Qdrant's capacity-planning guide adds
about 20% headroom on top; the optimizer's working memory lives in it. Sizing
guidance built on the same figures: docs/deployment/vector-db-sizing.md.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any, Optional

from app.services.vector_db.const.const import WRITE_PATH_PAYLOAD_INDEX_FIELDS
from app.services.vector_db.models import (
    CollectionMemoryFootprint,
    VectorDBMemoryReport,
)

GIB = 1024**3

# Qdrant's own process memory on a large collection (id tracker, segment
# metadata, allocator), outside the page cache the indexes need.
BASE_BYTES = 2 * GIB
# Floor for the base measured from Qdrant's own allocator: a fresh Qdrant 1.20.2 is resident at about 160 MiB.
MIN_BASE_BYTES = 256 * 1024**2
# Scalar quantization stores one byte per dimension plus one float per vector.
SCALAR_CORRECTION_BYTES_PER_POINT = 4
# HNSW links per point at m=16 (70-83 B measured); the graph grows linearly with m.
HNSW_BYTES_PER_POINT_AT_M16 = 80
SPARSE_INDEX_BYTES_PER_POINT = 50
# One keyword payload index entry, counted per (indexed field, point) pair.
PAYLOAD_INDEX_BYTES_PER_FIELD_POINT = 33
# Room above the working set for the optimizer's segment builds and allocator slack (Qdrant: "~20% headroom").
HEADROOM = 1.2
# Below this the index is too small for a shortfall to matter, and the fixed
# base figure (sized for large collections) would otherwise dominate the sum.
MIN_INDEX_BYTES_TO_WARN = 1 * GIB

_FLOAT32_BYTES = 4
_BINARY_BITS = {"one_bit": 1.0, "one_and_half_bits": 1.5, "two_bits": 2.0}
_TURBO_BITS = {"bits1": 1.0, "bits1_5": 1.5, "bits2": 2.0, "bits4": 4.0, "bits8": 8.0}
_DEFAULT_TURBO_BITS = "bits4"
_COLD = "cold"
_HOT_TIERS = ("pinned", "cached")
_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgtp]?)(i?)(b?)\s*$", re.IGNORECASE)
_UNIT_POWER = {"": 0, "k": 1, "m": 2, "g": 3, "t": 4, "p": 5}

STATUS_OK = "ok"
STATUS_INSUFFICIENT = "insufficient"
STATUS_UNKNOWN = "unknown"
# The working set fits, but part of what every query walks (the quantized copy or the graph) is cold, so search
# reads it from disk. Never "ok": a container reclaiming page cache evicts exactly these pages.
STATUS_LAYOUT_COLD = "layout_cold"
COLD_QUANTIZED = "quantized"
COLD_HNSW = "hnsw"

SOURCE_CONFIGURED = "configured"
SOURCE_HOST = "host"
# From 1.20 Qdrant reports its cgroup limit as ram_size when it runs under one, and the host's RAM when it does not
# (checked on 1.20.2). PipesHub cannot tell which, so the figure is labelled as Qdrant's own, not as either.
SOURCE_REPORTED = "reported"


def parse_memory_size(value: Optional[str]) -> Optional[int]:
    """Parse a container memory limit such as ``6G``, ``4Gi`` or ``512m``.

    Units are binary, as Docker reads them, whether or not they carry ``i``.
    Kubernetes reads a bare ``G`` as decimal, so a Helm value written that way
    comes out about 7% larger than Kubernetes enforces; the chart's own values
    use ``Gi``. Returns None for an empty or unreadable value.
    """
    if value is None:
        return None
    match = _SIZE_RE.match(str(value))
    if not match:
        return None
    number, unit, _binary, _suffix = match.groups()
    size = int(float(number) * (1024 ** _UNIT_POWER[unit.lower()]))
    return size if size > 0 else None


def _memory(structure: Any) -> str | None:  # noqa: ANN401
    if not isinstance(structure, Mapping):
        return None
    tier = structure.get("memory")
    return str(tier).lower() if tier else None


def payload_index_cold(params: Any) -> bool:  # noqa: ANN401 - raw JSON or the client's typed model
    """A payload index held on disk: ``memory: cold``, or the legacy ``on_disk: true`` without a tier."""
    def read(key: str) -> object:
        return params.get(key) if isinstance(params, Mapping) else getattr(params, key, None)

    tier = read("memory")
    tier = getattr(tier, "value", tier)
    if tier:
        return str(tier).lower() == _COLD
    return bool(read("on_disk"))


def _legacy_tier(structure: Any) -> str:  # noqa: ANN401
    """The tier of a structure without one: Qdrant maps ``on_disk: true`` (PipesHub's default) to cold, and
    ``on_disk`` false or absent (Qdrant's default) to RAM."""
    return _COLD if isinstance(structure, Mapping) and structure.get("on_disk") else "pinned"


def _pinned(cfg: Mapping[str, Any]) -> bool:
    tier = _memory(cfg)
    return tier == "pinned" if tier else bool(cfg.get("always_ram"))


def original_bytes(vector: Mapping[str, Any]) -> int:
    """Bytes per dimension of one dense vector's full-precision copy; Qdrant leaves datatype out for float32."""
    return 2 if vector.get("datatype") == "float16" else _FLOAT32_BYTES


def _quantized_bytes_per_point(
    dimension: int, quantization: Mapping[str, Any] | None, per_dimension: int
) -> tuple[str, int, bool, str | None]:
    """Return (kind, bytes per point, pinned in RAM, memory tier) for one dense vector."""
    if not quantization:
        # Without quantization the full vectors are what HNSW search reads.
        return "none", dimension * per_dimension, False, None
    if "scalar" in quantization:
        cfg = quantization.get("scalar") or {}
        return "scalar", dimension + SCALAR_CORRECTION_BYTES_PER_POINT, _pinned(cfg), _memory(cfg)
    if "product" in quantization:
        # The compression ratio is per float32 dimension, whatever the originals' datatype.
        cfg = quantization.get("product") or {}
        ratio_text = str(cfg.get("compression") or "x4").lower().lstrip("x")
        ratio = int(ratio_text) if ratio_text.isdigit() and int(ratio_text) > 0 else 4
        return "product", math.ceil(dimension * _FLOAT32_BYTES / ratio), _pinned(cfg), _memory(cfg)
    if "binary" in quantization:
        cfg = quantization.get("binary") or {}
        bits = _BINARY_BITS.get(str(cfg.get("encoding") or "one_bit"), 1.0)
        return "binary", math.ceil(dimension * bits / 8), _pinned(cfg), _memory(cfg)
    if "turbo" in quantization:
        cfg = quantization.get("turbo") or {}
        bits = _TURBO_BITS.get(str(cfg.get("bits") or _DEFAULT_TURBO_BITS), 4.0)
        return "turbo", math.ceil(dimension * bits / 8), _pinned(cfg), _memory(cfg)
    return "none", dimension * per_dimension, False, None


def _dense_vectors(params: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    vectors = params.get("vectors") or {}
    if not isinstance(vectors, Mapping):
        return []
    if "size" in vectors:
        return [vectors]
    return [v for v in vectors.values() if isinstance(v, Mapping) and "size" in v]


def collection_footprint(name: str, info: Mapping[str, Any]) -> CollectionMemoryFootprint:
    """Estimate one collection's search working set from ``GET /collections/{name}``.

    ``info`` is that response's ``result`` object.
    """
    points = int(info.get("points_count") or 0)
    config = info.get("config") or {}
    params = config.get("params") or {}
    collection_quantization = config.get("quantization_config")
    collection_m = (config.get("hnsw_config") or {}).get("m", 16)

    quantized = 0
    originals = 0
    hnsw = 0
    kinds: list[str] = []
    cold: set[str] = set()
    always_ram = False
    for vector in _dense_vectors(params):
        dimension = int(vector.get("size") or 0)
        per_dimension = original_bytes(vector)
        kind, per_point, pinned, tier = _quantized_bytes_per_point(
            dimension, vector.get("quantization_config") or collection_quantization, per_dimension
        )
        kinds.append(kind)
        always_ram = always_ram or pinned
        originals_tier = _memory(vector)
        if kind == "none":
            # The originals are what search reads, so their own tier decides.
            tier = originals_tier
        elif originals_tier in _HOT_TIERS:
            originals += points * dimension * per_dimension
        # Quantized vectors without a tier inherit the originals' placement (Memory tiers, legacy mapping).
        if (tier or ("pinned" if pinned else originals_tier or _legacy_tier(vector))) == _COLD and points:
            cold.add(COLD_QUANTIZED)
        quantized += points * per_point
        m = (vector.get("hnsw_config") or {}).get("m", collection_m)
        hnsw_config = {**(config.get("hnsw_config") or {}), **(vector.get("hnsw_config") or {})}
        hnsw_tier = _memory(hnsw_config) or _legacy_tier(hnsw_config)
        if hnsw_tier == _COLD and points and m:
            cold.add(COLD_HNSW)
        hnsw += int(points * HNSW_BYTES_PER_POINT_AT_M16 * (m or 0) / 16)

    sparse_vectors = params.get("sparse_vectors") or {}
    hot_sparse = [
        v for v in sparse_vectors.values()
        if _memory((v or {}).get("index") if isinstance(v, Mapping) else None) != _COLD
    ]
    sparse = points * SPARSE_INDEX_BYTES_PER_POINT * len(hot_sparse)

    payload_schema = info.get("payload_schema") or {}
    warm = {
        name: int((schema or {}).get("points") or 0)
        for name, schema in payload_schema.items()
        if not payload_index_cold((schema or {}).get("params"))
    }
    payload = sum(warm.values()) * PAYLOAD_INDEX_BYTES_PER_FIELD_POINT
    write_path = sum(n for name, n in warm.items() if name in WRITE_PATH_PAYLOAD_INDEX_FIELDS)

    return CollectionMemoryFootprint(
        name=name,
        points=points,
        quantization="+".join(sorted(set(kinds))) or "none",
        always_ram=always_ram,
        quantized_vectors_bytes=quantized,
        hnsw_bytes=hnsw,
        sparse_index_bytes=sparse,
        payload_index_bytes=payload,
        original_vectors_bytes=originals,
        write_path_payload_index_bytes=write_path * PAYLOAD_INDEX_BYTES_PER_FIELD_POINT,
        segments=int(info.get("segments_count") or 0),
        cold_hot_path=tuple(sorted(cold)),
    )


def node_share(info: Mapping[str, Any], nodes: int) -> float:
    """Fraction of a collection the busiest node holds.

    A node holds ``ceil(shards * replicas / nodes)`` shard copies at most, each
    ``1 / shards`` of the collection. On a single node this is 1.
    """
    params = (info.get("config") or {}).get("params") or {}
    shards = max(int(params.get("shard_number") or 1), 1)
    replicas = max(int(params.get("replication_factor") or 1), 1)
    nodes = max(int(nodes or 1), 1)
    copies = min(math.ceil(shards * replicas / nodes), shards)
    return copies / shards


def assess_memory(
    collections: Mapping[str, Mapping[str, Any]],
    *,
    configured_limit_bytes: Optional[int],
    host_ram_bytes: Optional[int],
    nodes: int = 1,
    reported_is_container_limit: bool = False,
    process_resident_bytes: Optional[int] = None,
) -> VectorDBMemoryReport:
    """Compare the per-node working set of every collection with Qdrant's memory.

    ``configured_limit_bytes`` is Qdrant's container limit as the deployment
    states it (QDRANT_MEMORY_LIMIT). ``host_ram_bytes`` is the machine's RAM as
    Qdrant reports it. Before 1.20 that figure ignores container limits, so on its
    own it can only prove a shortfall, never that memory is enough: with only the
    host figure the status is ``insufficient`` or ``unknown``, never ``ok``. From
    1.20 Qdrant reports its container limit there (``reported_is_container_limit``),
    which is as good as a configured limit.

    ``process_resident_bytes`` is Qdrant's allocator-resident memory (telemetry ``memory.resident_bytes``). The base
    is then what it holds beyond the heap structures counted here (pinned quantized copies and payload indexes),
    floored at ``MIN_BASE_BYTES``; without it the base is ``BASE_BYTES``, sized for a large collection.
    """
    footprints = [collection_footprint(name, info) for name, info in collections.items()]
    index_bytes = int(
        sum(
            fp.index_bytes * node_share(collections[fp.name], nodes)
            for fp in footprints
        )
    )
    base = BASE_BYTES
    if process_resident_bytes:
        heap = sum(
            ((fp.quantized_vectors_bytes if fp.always_ram else 0) + fp.payload_index_bytes)
            * node_share(collections[fp.name], nodes)
            for fp in footprints
        )
        base = max(MIN_BASE_BYTES, int(process_resident_bytes - heap))
    needed = int(index_bytes * HEADROOM) + base
    points = sum(fp.points for fp in footprints)

    available: Optional[int] = None
    source: Optional[str] = None
    if configured_limit_bytes:
        available, source = configured_limit_bytes, SOURCE_CONFIGURED
        if host_ram_bytes and host_ram_bytes < configured_limit_bytes:
            available, source = host_ram_bytes, SOURCE_REPORTED if reported_is_container_limit else SOURCE_HOST
    elif host_ram_bytes:
        available, source = host_ram_bytes, SOURCE_REPORTED if reported_is_container_limit else SOURCE_HOST

    if available is None:
        status = STATUS_UNKNOWN
    elif needed > available and index_bytes >= MIN_INDEX_BYTES_TO_WARN:
        status = STATUS_INSUFFICIENT
    elif source == SOURCE_HOST and not configured_limit_bytes:
        status = STATUS_UNKNOWN
    elif any(fp.cold_hot_path for fp in footprints):
        status = STATUS_LAYOUT_COLD
    else:
        status = STATUS_OK

    return VectorDBMemoryReport(
        status=status,
        needed_bytes=needed,
        index_bytes=index_bytes,
        base_bytes=base,
        available_bytes=available,
        available_source=source,
        points=points,
        nodes=max(int(nodes or 1), 1),
        collections=footprints,
    )
