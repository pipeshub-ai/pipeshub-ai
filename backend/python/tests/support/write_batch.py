"""Write one batch through the same writer a record's batches go through."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock


async def write_batch(
    store: Any, documents: list, record_id: str, collection: str, presence: Any = None, fence: Any = None, **kwargs: Any,  # noqa: ANN401
) -> None:
    """``_embed_and_upsert_documents`` on a real ``PointWriter`` (``store._point_writer``), drained before it returns."""
    if fence is None:
        fence = await store._precision_guard().capture(collection)
    async with store._point_writer(collection, fence) as writer:
        await store._embed_and_upsert_documents(documents, record_id, collection, presence, fence, writer=writer, **kwargs)
        await writer.drain()


def with_write_path_defaults(service: Any) -> Any:  # noqa: ANN401 - any mock or store stand-in, returned as given
    """The parts of a store the point writer reads: wire constants (synchronous), ``prepare_points`` (the identity) and ``strong_reads``."""
    import contextlib as _contextlib

    from app.services.vector_db.models import WireCosts

    service.wire_costs = MagicMock(return_value=WireCosts(
        per_point=320, dense_per_dim=25, sparse_per_nnz=36, payload_factor=1.25, per_key=24, text_escaped=True, per_flush=16_384,
    ))
    service.prepare_points = AsyncMock(side_effect=lambda points: points)
    service.strong_reads = MagicMock(side_effect=lambda: _contextlib.nullcontext())
    return service
