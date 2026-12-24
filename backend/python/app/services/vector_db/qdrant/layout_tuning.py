"""Qdrant's side of the layout autotuner: read a collection's layout, tell whether a rebuild runs, change it.

Kept out of ``qdrant.py`` so the service only delegates; the parsing is pure and tested on its own.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from qdrant_client.http.models import HnswConfigDiff, VectorParamsDiff

from app.services.vector_db.layout_autotune.model import LayoutSnapshot, ServerVersion
from app.services.vector_db.models import DenseQuantization, MemoryTier
from app.services.vector_db.qdrant.memory_sizing import (
    payload_index_cold,
    untiered_copy_tier,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.services.vector_db.qdrant.qdrant import QdrantService

# The optimizer that rewrites segments after a collection's config changed (Qdrant 1.20 names it so).
CONFIG_MISMATCH_OPTIMIZER = "config mismatch"
# GET /collections/{name}/optimizations lists running optimizers from this release.
OPTIMIZATIONS_ENDPOINT_SINCE: ServerVersion = (1, 17, 0)


def _text(value: object) -> str:
    raw = getattr(value, "value", value)
    return str(raw) if raw is not None else ""


def snapshot_from_info(name: str, info: object, server_version: ServerVersion | None) -> LayoutSnapshot:
    """The layout of collection ``name`` from Qdrant's collection info (the client's typed model)."""
    from app.services.vector_db.qdrant.qdrant import (
        _current_quantization,
        _dense_quantization_config,
        _dense_quantization_of,
        _named,
    )

    config = getattr(info, "config", None)
    current = _current_quantization(_dense_quantization_config(config)[0])
    dense = _named(getattr(getattr(config, "params", None), "vectors", None), "dense")
    # No quantization reads as NONE, as everywhere else, so the planner sees an unquantized collection as one.
    quantization = _dense_quantization_of(current)
    if current is not None and quantization.memory is None:
        # Where Qdrant holds an untiered copy: always_ram pins it, else it follows the originals (Memory tiers page).
        tier = MemoryTier.PINNED if current.always_ram else MemoryTier(untiered_copy_tier(
            _text(getattr(dense, "memory", None)) or None, getattr(dense, "on_disk", None)))
        quantization = replace(quantization, memory=tier)
    hnsw = getattr(config, "hnsw_config", None)
    hnsw_memory = _text(getattr(hnsw, "memory", None))
    schema = getattr(info, "payload_schema", None) or {}
    return LayoutSnapshot(
        collection=name,
        points=int(getattr(info, "points_count", 0) or 0),
        quantization=quantization,
        hnsw_memory=MemoryTier(hnsw_memory) if hnsw_memory in {t.value for t in MemoryTier} else None,
        indexed_payload_fields=frozenset(schema),
        cold_payload_indexes=frozenset(
            field for field, entry in schema.items() if payload_index_cold(getattr(entry, "params", None))
        ),
        server_version=server_version,
        original_bits_per_dimension=16.0 if _text(getattr(dense, "datatype", None)) == "float16" else 32.0,
    )


def rebuild_running_from_optimizations(body: Mapping[str, Any]) -> bool:
    """Whether Qdrant's optimization listing shows a layout rebuild at work or still queued.

    Between two segments a rebuild can have nothing running while the rest of it waits in the queue.
    """
    return any(
        (entry or {}).get("optimizer") == CONFIG_MISMATCH_OPTIMIZER
        for key in ("running", "queued")
        for entry in body.get(key) or ()
    )


async def layout_snapshot(service: QdrantService, collection_name: str) -> LayoutSnapshot | None:
    from app.services.vector_db.qdrant.qdrant import _is_not_found_error

    service._assert_connected()
    try:
        info = await service.client.get_collection(collection_name)  # type: ignore[union-attr]
    except Exception as exc:
        if _is_not_found_error(exc):
            return None
        raise
    return snapshot_from_info(collection_name, info, await service._server_version())


async def layout_rebuild_running(service: QdrantService, collection_name: str) -> bool | None:
    from app.services.vector_db.qdrant.qdrant import _optimizers_idle

    service._assert_connected()
    version = await service._server_version()
    if version is not None and version >= OPTIMIZATIONS_ENDPOINT_SINCE:
        body = await service._rest_get(f"/collections/{quote(collection_name, safe='')}/optimizations?with=queued")
        return rebuild_running_from_optimizations(body)
    # An older server only says whether anything is pending; any pending work then counts as a rebuild.
    info = await service.client.get_collection(collection_name)  # type: ignore[union-attr]
    return not _optimizers_idle(info)


async def set_payload_index_tier(
    service: QdrantService, collection_name: str, fields: Mapping[str, dict], tier: MemoryTier
) -> None:
    # Re-creating an existing index with other params moves it in place (no segment rewrite on 1.20).
    for field, schema in fields.items():
        await service.create_index(collection_name, field, {**schema, "memory": tier.value})


async def set_dense_quantization(
    service: QdrantService,
    collection_name: str,
    quantization: DenseQuantization,
    hnsw_memory: MemoryTier | None,
) -> None:
    from app.services.vector_db.models import CollectionConfig, StorageTiers
    from app.services.vector_db.qdrant.qdrant import (
        _current_quantization,
        _dense_quantization_config,
        _keeping_unset,
        _memory,
        _quantization_model,
    )

    service._assert_connected()
    target = CollectionConfig(
        quantization=quantization.kind,
        quantization_configured=True,
        turbo_bits=quantization.turbo_bits,
        binary_encoding=quantization.binary_encoding,
        tiers=StorageTiers(quantized=quantization.memory, hnsw=hnsw_memory),
    )
    await service._require_server_for(target, collection_name)
    info = await service.client.get_collection(collection_name)  # type: ignore[union-attr]
    current, per_vector = _dense_quantization_config(getattr(info, "config", None))
    # Qdrant replaces the quantization config whole: keep what this step does not name, such as a binary query encoding.
    target = _keeping_unset(target, _current_quantization(current))
    model = _quantization_model(
        quantization.kind,
        always_ram=quantization.memory == MemoryTier.PINNED,
        memory=_memory(quantization.memory),
        binary_encoding=target.binary_encoding,
        binary_query_encoding=target.binary_query_encoding,
        turbo_bits=target.turbo_bits,
    )
    # One update, so the quantization and the graph's tier are rewritten in a single pass.
    kwargs: dict[str, object] = (
        {"vectors_config": {"dense": VectorParamsDiff(quantization_config=model)}}
        if per_vector else {"quantization_config": model}
    )
    if hnsw_memory is not None:
        kwargs["hnsw_config"] = HnswConfigDiff(memory=_memory(hnsw_memory))
    await service.client.update_collection(collection_name=collection_name, **kwargs)  # type: ignore[union-attr]
    service._forget_dense_quantization(collection_name)
