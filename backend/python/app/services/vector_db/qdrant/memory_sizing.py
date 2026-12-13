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

Qdrant 1.19+ memory tiers move a structure in or out of that set. ``pinned``
and ``cached`` count toward it (full-precision vectors included, when cached).
``cold`` does not: the operator chose to read it from disk on demand, and for the
originals that leaves only the rescoring reads, which were never counted. A
structure without a tier keeps the figure above whatever its legacy ``on_disk``
flag says, because every query walks it either way. Full-precision vectors take
the bytes of the collection's datatype: 2 per dimension for float16, else 4.

The per-point figures below were measured on a 5.08M-point collection (1536
dimensions, int8 scalar quantization, HNSW m=16, five keyword payload indexes).
The estimate lands within about 5% of the file sizes on disk, on the low side,
because points deleted but not yet vacuumed are not counted. Sizing guidance
built on the same figures: docs/deployment/vector-db-sizing.md.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any, Optional

from app.services.vector_db.layout_autotune.model import BALANCED_QUANTIZATION
from app.services.vector_db.models import (
    CollectionMemoryFootprint,
    VectorDBMemoryReport,
)

GIB = 1024**3

# Qdrant's own process memory on a large collection (id tracker, segment
# metadata, allocator), outside the page cache the indexes need.
BASE_BYTES = 2 * GIB
# Scalar quantization stores one byte per dimension plus one float per vector.
SCALAR_CORRECTION_BYTES_PER_POINT = 4
# HNSW links per point at m=16; the graph grows linearly with m.
HNSW_BYTES_PER_POINT_AT_M16 = 60
SPARSE_INDEX_BYTES_PER_POINT = 50
# One keyword payload index entry, counted per (indexed field, point) pair.
PAYLOAD_INDEX_BYTES_PER_FIELD_POINT = 65
# Writing needs more than search: a merge reads every full-precision vector of the segment it builds, at random, while
# it builds the graph, so those vectors have to fit in the page cache next to the search working set; when they do not, the merge reads them back
# from disk again and again (15-23 GiB per test run there). Without max_segment_size, Qdrant 1.20 built segments of
# about 200 MB of vectors per CPU (0.6-0.85 GiB at 4 CPUs). Write buffers need nothing on top of BASE_BYTES: with 4
# writers, Qdrant's peak process memory (2.33 GiB) stayed below base plus the pinned and in-memory structures (3.5 GiB).
# Calibrated on that collection at 4 GiB (1.33M stored 3072-dim float16 vectors, 2-bit pinned): uncapped it needs
# 4.4 GiB for writes and thrashed; at 300000 KB it needs 3.9 GiB and ran without thrashing.
UNCAPPED_SEGMENT_BYTES_PER_CORE = 200 * 1024**2
# The cap PipesHub creates collections with (QDRANT_MAX_SEGMENT_SIZE_KB): what the report recommends when an uncapped
# merge does not fit and a capped one does.
RECOMMENDED_MAX_SEGMENT_SIZE_KB = 300_000
RECOMMEND_SEGMENT_CAP = "cap_segments"
# Below this the index is too small for a shortfall to matter when the limit
# covers the fixed base figure. A limit under BASE_BYTES is always a shortfall,
# whatever the index size: Qdrant needs the base figure on its own.
MIN_INDEX_BYTES_TO_WARN = 1 * GIB

_FLOAT32_BYTES = 4
_BINARY_BITS = {"one_bit": 1.0, "one_and_half_bits": 1.5, "two_bits": 2.0}
_TURBO_BITS = {"bits1": 1.0, "bits1_5": 1.5, "bits2": 2.0, "bits4": 4.0, "bits8": 8.0}
# What Qdrant applies to a turbo config that states no bits; an existing collection is sized as it is stored.
_DEFAULT_TURBO_BITS = "bits4"
# A collection that does not exist yet (no points, no quantization stored) is sized the way the app creates it.
CREATION_DEFAULT_QUANTIZATION: dict[str, Any] = {
    "turbo": {
        "bits": BALANCED_QUANTIZATION.turbo_bits.value,
        "memory": BALANCED_QUANTIZATION.memory.value,
    }
}
_COLD = "cold"
_HOT_TIERS = ("pinned", "cached")
_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgtp]?)(i?)(b?)\s*$", re.IGNORECASE)
_UNIT_POWER = {"": 0, "k": 1, "m": 2, "g": 3, "t": 4, "p": 5}

STATUS_OK = "ok"
STATUS_INSUFFICIENT = "insufficient"
STATUS_UNKNOWN = "unknown"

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
    return [v for _, v in named_dense_vectors(params)]


def named_dense_vectors(params: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    """Each dense vector with its name; an unnamed (single) vector is named ``""``, as telemetry names it."""
    vectors = params.get("vectors") or {}
    if not isinstance(vectors, Mapping):
        return []
    if "size" in vectors:
        return [("", vectors)]
    return [(k, v) for k, v in vectors.items() if isinstance(v, Mapping) and "size" in v]


def collection_footprint(
    name: str, info: Mapping[str, Any], stored_vectors: Mapping[str, float] | None = None
) -> CollectionMemoryFootprint:
    """Estimate one collection's search working set from ``GET /collections/{name}``.

    ``info`` is that response's ``result`` object. ``stored_vectors`` is, per dense vector name, the vectors the
    collection's segments hold, from telemetry: points deleted but not yet vacuumed keep their quantized vector and
    graph links until the optimizer rewrites their segment, so these are counted for those structures when known
    (8-19% more on a collection under steady updates).
    """
    points = int(info.get("points_count") or 0)
    stored_vectors = stored_vectors or {}
    config = info.get("config") or {}
    params = config.get("params") or {}
    collection_quantization = config.get("quantization_config")
    if not collection_quantization and points == 0 and not stored_vectors:
        collection_quantization = CREATION_DEFAULT_QUANTIZATION
    collection_m = (config.get("hnsw_config") or {}).get("m", 16)

    collection_hnsw_tier = _memory(config.get("hnsw_config"))

    quantized = 0
    originals = 0
    hnsw = 0
    kinds: list[str] = []
    always_ram = False
    most_held = points
    full_vectors = 0
    for vector_name, vector in named_dense_vectors(params):
        held = max(points, int(stored_vectors.get(vector_name) or 0))
        most_held = max(most_held, held)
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
        full_vectors += held * dimension * per_dimension
        if tier != _COLD:
            quantized += held * per_point
        m = (vector.get("hnsw_config") or {}).get("m", collection_m)
        hnsw_tier = _memory(vector.get("hnsw_config")) or collection_hnsw_tier
        if hnsw_tier != _COLD:
            hnsw += int(held * HNSW_BYTES_PER_POINT_AT_M16 * (m or 0) / 16)

    sparse_vectors = params.get("sparse_vectors") or {}
    hot_sparse = [
        v for v in sparse_vectors.values()
        if _memory((v or {}).get("index") if isinstance(v, Mapping) else None) != _COLD
    ]
    sparse = points * SPARSE_INDEX_BYTES_PER_POINT * len(hot_sparse)

    payload_schema = info.get("payload_schema") or {}
    field_points = sum(
        int((schema or {}).get("points") or 0)
        for schema in payload_schema.values()
        if not payload_index_cold((schema or {}).get("params"))
    )
    payload = field_points * PAYLOAD_INDEX_BYTES_PER_FIELD_POINT

    cap_kb = (config.get("optimizer_config") or {}).get("max_segment_size")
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
        stored_vectors=most_held,
        full_vector_bytes=full_vectors,
        max_segment_size_kb=int(cap_kb) if cap_kb else None,
    )


def largest_merge_bytes(
    fp: CollectionMemoryFootprint, cores: int | None, cap_kb: int | None = None, share: float = 1.0
) -> int:
    """The full-precision vectors one merge in this collection reads: a segment's worth, at most what the node holds.

    ``cap_kb`` replaces the collection's own cap (to price a recommended one). Uncapped, the segment size follows
    Qdrant's CPU count; with none known, one CPU (an estimate that can only fall short, never alarm wrongly).
    ``share`` is the part of the collection the node holds (``node_share``).
    """
    cap = cap_kb if cap_kb is not None else fp.max_segment_size_kb
    segment = cap * 1024 if cap else UNCAPPED_SEGMENT_BYTES_PER_CORE * max(int(cores or 1), 1)
    return min(segment, int(fp.full_vector_bytes * share))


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
    cores: int | None = None,
    stored_vectors: Mapping[str, Mapping[str, int]] | None = None,
) -> VectorDBMemoryReport:
    """Compare the per-node working set of every collection with Qdrant's memory.

    ``configured_limit_bytes`` is Qdrant's container limit as the deployment
    states it (QDRANT_MEMORY_LIMIT). ``host_ram_bytes`` is the machine's RAM as
    Qdrant reports it. Before 1.20 that figure ignores container limits, so on its
    own it can only prove a shortfall, never that memory is enough: with only the
    host figure the status is ``insufficient`` or ``unknown``, never ``ok``. From
    1.20 Qdrant reports its container limit there (``reported_is_container_limit``),
    which is as good as a configured limit.

    Writing is judged on its own (``write_status``): search plus the page cache the largest merge reads
    (``largest_merge_bytes``). A deployment that rarely indexes can be fine for search and short for a big
    sync; the search verdict stays what it was. When writing is short only because merges are uncapped, and the
    recommended cap would fit, ``recommendation`` says so. ``cores`` is Qdrant's CPU count and ``stored_vectors``
    each collection's stored dense vectors per vector name on the answering node, both from telemetry when it answers.
    A node's stored count is scaled up by its share of the collection, so that the per-node figure below keeps it.
    """
    stored_vectors = stored_vectors or {}
    shares = {name: node_share(info, nodes) for name, info in collections.items()}
    footprints = [
        collection_footprint(
            name, info, {k: v / shares[name] for k, v in (stored_vectors.get(name) or {}).items()}
        )
        for name, info in collections.items()
    ]
    index_bytes = int(
        sum(
            fp.index_bytes * node_share(collections[fp.name], nodes)
            for fp in footprints
        )
    )
    needed = index_bytes + BASE_BYTES
    points = sum(fp.points for fp in footprints)

    available: Optional[int] = None
    source: Optional[str] = None
    if configured_limit_bytes:
        available, source = configured_limit_bytes, SOURCE_CONFIGURED
        if host_ram_bytes and host_ram_bytes < configured_limit_bytes:
            available, source = host_ram_bytes, SOURCE_REPORTED if reported_is_container_limit else SOURCE_HOST
    elif host_ram_bytes:
        available, source = host_ram_bytes, SOURCE_REPORTED if reported_is_container_limit else SOURCE_HOST

    def verdict(wanted: int) -> str:
        if available is None:
            return STATUS_UNKNOWN
        if wanted > available and (index_bytes >= MIN_INDEX_BYTES_TO_WARN or available < BASE_BYTES):
            return STATUS_INSUFFICIENT
        if source == SOURCE_HOST and not configured_limit_bytes:
            return STATUS_UNKNOWN
        return STATUS_OK

    status = verdict(needed)
    merge = max((largest_merge_bytes(fp, cores, share=shares[fp.name]) for fp in footprints), default=0)
    write_needed = needed + merge
    write_status = verdict(write_needed)
    recommendation = None
    if write_status == STATUS_INSUFFICIENT and any(fp.max_segment_size_kb is None for fp in footprints):
        capped = max(
            (
                largest_merge_bytes(fp, cores, fp.max_segment_size_kb or RECOMMENDED_MAX_SEGMENT_SIZE_KB, shares[fp.name])
                for fp in footprints
            ),
            default=0,
        )
        # Only when the capped figure can be shown to fit: a host's RAM alone never proves that.
        if verdict(needed + capped) == STATUS_OK:
            recommendation = RECOMMEND_SEGMENT_CAP

    return VectorDBMemoryReport(
        status=status,
        needed_bytes=needed,
        index_bytes=index_bytes,
        base_bytes=BASE_BYTES,
        available_bytes=available,
        available_source=source,
        points=points,
        nodes=max(int(nodes or 1), 1),
        collections=footprints,
        write_needed_bytes=write_needed,
        write_status=write_status,
        recommendation=recommendation,
    )
