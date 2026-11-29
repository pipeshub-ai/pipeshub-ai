"""Qdrant memory estimates for a policy's point count, through ``memory_sizing.collection_footprint``.

With a scratch collection's ``GET /collections/{name}`` result the estimate is that collection scaled to a
target point count (its payload-index entries per point kept). Without one (a dry run) the collection is
described as production creates it: scalar int8 quantization, HNSW m=16, one sparse vector, and
``PAYLOAD_FIELDS_PER_POINT`` indexed payload fields per point.
"""
from __future__ import annotations

import copy
from typing import Any

from app.services.vector_db.qdrant.memory_sizing import collection_footprint

# virtualRecordId, orgId, blockId and connectorIds on every point (the measured collection had five indexes).
PAYLOAD_FIELDS_PER_POINT = 4
_FLOAT32 = 4


def production_info(points: int, dim: int) -> dict[str, Any]:
    return {
        "points_count": points,
        "config": {
            "params": {"vectors": {"dense": {"size": dim, "on_disk": True}}, "sparse_vectors": {"sparse": {}}},
            "quantization_config": {"scalar": {"type": "int8", "quantile": 0.95, "always_ram": False}},
            "hnsw_config": {"m": 16},
        },
        "payload_schema": {"fields": {"points": points * PAYLOAD_FIELDS_PER_POINT}},
    }


def scaled_info(info: dict[str, Any], points: int) -> dict[str, Any]:
    out = copy.deepcopy(info)
    have = int(info.get("points_count") or 0)
    factor = points / have if have else 0.0
    out["points_count"] = points
    for schema in (out.get("payload_schema") or {}).values():
        if isinstance(schema, dict) and "points" in schema:
            schema["points"] = int(int(schema.get("points") or 0) * factor)
    return out


def estimate(points: int, dim: int, info: dict[str, Any] | None = None) -> dict[str, Any]:
    """Search working set (``indexBytes``, what should fit in page cache) and full-precision vectors on disk."""
    source = scaled_info(info, points) if info and info.get("points_count") else production_info(points, dim)
    footprint = collection_footprint("estimate", source).to_dict()
    footprint.pop("name", None)
    footprint["fullVectorsDiskBytes"] = points * dim * _FLOAT32
    footprint["source"] = "scratch collection" if info and info.get("points_count") else "production config"
    return footprint
