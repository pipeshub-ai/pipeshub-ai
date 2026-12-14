"""What a vector store offers the autotuner. Only stores that can change a live collection's layout implement
it; every other store is left alone, so ``IVectorDBService`` gains nothing every store would have to stub."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.services.vector_db.layout_autotune.model import LayoutSnapshot
    from app.services.vector_db.models import DenseQuantization, MemoryTier


@runtime_checkable
class LayoutTunable(Protocol):
    async def layout_snapshot(self, collection_name: str) -> LayoutSnapshot | None:
        """The collection's current layout, or None when it does not exist."""

    async def layout_rebuild_running(self, collection_name: str) -> bool | None:
        """Whether a layout rebuild is still rewriting segments; None when the store cannot tell."""

    async def set_payload_index_tier(
        self, collection_name: str, fields: Mapping[str, dict], tier: MemoryTier
    ) -> None:
        """Move existing payload indexes (field → the schema ``create_index`` takes) to ``tier``, in place."""

    async def set_dense_quantization(
        self, collection_name: str, quantization: DenseQuantization, hnsw_memory: MemoryTier | None
    ) -> None:
        """Requantize the dense vectors (and place the graph), as one rebuild."""
