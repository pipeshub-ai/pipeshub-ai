"""``MemoryIndex``: memory's points in the managed ``CollectionType.MEMORY`` collection, on any vector store.

Rules this keeps (MEM-V2 V1.3):

- Every call names a partition key, and every filter pins ``metadata.orgId`` and the partition. The one exception is
  ``partitions_held``: the owner sweep's job is to find partitions nobody names any more.
- Deletes are by filter only (the stores have no delete by id).
- The collection goes through ``CollectionRegistry`` (manifest, dimension and embedder guard, payload indexes) and every
  point is tagged with the collection's epoch (``metadata.embedEpoch``): the epoch is the index's generation.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from app.core.org_context import spawn_detached
from app.modules.memory_index.exact_field import CanonicalLineOnly, ExactField
from app.modules.memory_index.items import (
    MemoryItem,
    PartitionKey,
    base_point_id,
    payload_of,
)
from app.services.vector_db.collections import CollectionType
from app.services.vector_db.const.const import EMBED_EPOCH_FIELD, ORG_ID_FIELD
from app.services.vector_db.memory_fields import (
    MEMORY_ITEM_ID_FIELD,
    MEMORY_ITEM_VERSION_FIELD,
    MEMORY_OWNER_ID_FIELD,
    MEMORY_PARTITION_KEY_FIELD,
    MEMORY_RECORD_ID_FIELD,
    MEMORY_SCOPE_FIELD,
)
from app.services.vector_db.models import VectorPoint
from app.services.vector_db.strategy import RecordContext

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.modules.memory_index.watermarks import ProjectionWatermarks
    from app.services.vector_db.collection_epoch import CollectionEpochs, Fence
    from app.services.vector_db.collection_registry import CollectionRegistry
    from app.services.vector_db.interface.vector_db import IVectorDBService

_SCROLL_PAGE = 512
# Ids per delete request: a filter's IN-list stays well under every store's limit.
_DELETE_BATCH = 256


class Outcome(str, Enum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True)
class Coverage:
    """Whether the index may answer ``none`` for a partition; ``reason`` is ``index_rebuilding`` or ``index_lagging``."""

    outcome: Outcome
    reason: str | None = None


@dataclass(frozen=True)
class IndexedItem:
    item_id: str
    version: str
    epoch: str
    generation: int = 0


def _pin(org_id: str, partition: PartitionKey, **more: object) -> dict[str, object]:
    if not org_id:
        raise ValueError("a memory index call names its org")
    return {ORG_ID_FIELD: org_id, MEMORY_PARTITION_KEY_FIELD: str(partition), MEMORY_OWNER_ID_FIELD: partition.owner_id, **more}


class MemoryIndex:
    def __init__(
        self,
        vector_db: IVectorDBService,
        registry: CollectionRegistry,
        epochs: CollectionEpochs,
        watermarks: ProjectionWatermarks,
        exact: ExactField | None = None,
    ) -> None:
        self._db = vector_db
        self._registry = registry
        self._epochs = epochs
        self._watermarks = watermarks
        self._exact = exact or CanonicalLineOnly()
        self.collection = registry.resolve_write_collection(RecordContext(org_id="", collection_type=CollectionType.MEMORY))
        # A store with one embedding space per org (pgvector) ties the model to each org's space and refuses a write of another;
        # the shared collection's manifest then names no model, so one org's model change never relabels every org's memory.
        self._model_per_org = getattr(vector_db.get_capabilities(), "spaces_per_org", False) is True

    # -- generation ------------------------------------------------------------------------------------------

    async def ensure(self, org_id: str, dimension: int, model: str) -> None:
        """Create the collection on first use (and its payload indexes), recording the model in the manifest."""
        ctx = RecordContext(
            org_id=org_id, collection_type=CollectionType.MEMORY, embedding_model=self._fenced_model(model), embedding_dimension=dimension,
        )
        # Outside the caller's org: creating a collection is a deployment-level catalog write (on pgvector a jobs path run under
        # ``org_context.system``, which refuses to start inside an org's scope).
        await spawn_detached(self._registry.ensure_collection(ctx, dimension), name="memory-index-ensure")

    def _fenced_model(self, model: str) -> str | None:
        return None if self._model_per_org else model

    async def fence(self) -> Fence:
        return await self._epochs.capture(self.collection)

    async def moved(self, fence: Fence) -> bool:
        return await self._epochs.moved(fence)

    async def generation(self, org_id: str) -> int:
        """The org's generation of the projection: bumped by an org-scoped model change (the collection's epoch is not)."""
        return await self._watermarks.generation(self.collection, org_id)

    async def begin_reset(self, org_id: str) -> int:
        """Invalidate every watermark of the org at once, including one a pass still in flight would write, until ``finish_reset``."""
        return await self._watermarks.begin_reset(self.collection, org_id)

    async def finish_reset(self, org_id: str) -> int:
        return await self._watermarks.finish_reset(self.collection, org_id)

    async def known_epochs(self) -> set[str]:
        """Every epoch token the collection has had so far: a pass reads it before it writes, so an epoch made later is not in it."""
        return set(await self._epochs.states(self.collection))

    async def coverage(self, org_id: str, partition: PartitionKey, authority_seq: int) -> Coverage:
        """``complete`` only when the partition's watermark, under the current epoch and the org's current generation, has
        reached ``authority_seq``."""
        if authority_seq <= 0:
            return Coverage(Outcome.COMPLETE)
        mark = await self._watermarks.get(self.collection, org_id, partition)
        if mark is None:
            return Coverage(Outcome.INCOMPLETE, "index_lagging")
        generation, resetting = await self._watermarks.generation_state(self.collection, org_id)
        if resetting or mark.epoch != await self._epochs.current(self.collection) or mark.generation != generation:
            return Coverage(Outcome.INCOMPLETE, "index_rebuilding")
        if mark.seq < authority_seq:
            return Coverage(Outcome.INCOMPLETE, "index_lagging")
        return Coverage(Outcome.COMPLETE)

    # -- writes ----------------------------------------------------------------------------------------------

    async def upsert(
        self, org_id: str, items: Sequence[MemoryItem], vectors: Sequence[Sequence[float]], fence: Fence, model: str,
        generation: int = 0,
    ) -> None:
        if len(items) != len(vectors):
            raise ValueError("one vector per item")
        if not items:
            return
        # Read fresh right before the write: the collection may have been relabelled for another model since it was ensured.
        await self._registry.check_writer_model(self.collection, self._fenced_model(model), fence)
        points = [
            VectorPoint(
                id=fence.point_id(base_point_id(org_id, item.partition, item.item_id)),
                dense_vector=list(vector),
                payload=payload_of(org_id, item, fence, model, self._exact, generation),
            )
            for item, vector in zip(items, vectors, strict=True)
        ]
        await self._db.upsert_points(self.collection, points)

    async def delete_items(self, org_id: str, partition: PartitionKey, item_ids: Sequence[str]) -> None:
        ids = sorted(set(item_ids))
        for start in range(0, len(ids), _DELETE_BATCH):
            await self._delete(_pin(org_id, partition, **{MEMORY_ITEM_ID_FIELD: ids[start:start + _DELETE_BATCH]}))

    async def delete_version(self, org_id: str, partition: PartitionKey, item_id: str, version: str) -> None:
        """Delete one projected version of an item (a write the verify found already superseded)."""
        await self._delete(_pin(org_id, partition, **{MEMORY_ITEM_ID_FIELD: item_id, MEMORY_ITEM_VERSION_FIELD: version}))

    async def delete_epochs(self, org_id: str, partition: PartitionKey, epochs: Sequence[str]) -> None:
        """The partition's points written under these (superseded) epochs: stragglers of a rebuild. Only epochs a pass knew of
        when it began are named, so the points of an epoch made since (another pass's) are never taken."""
        if epochs:
            await self._delete(_pin(org_id, partition, **{EMBED_EPOCH_FIELD: sorted(epochs)}))

    async def delete_partition(self, org_id: str, partition: PartitionKey) -> None:
        # The watermark first: one left over a partition whose points are gone would vouch for them; a failed delete raises
        # before any point goes, so a retry still finds the partition.
        await self._watermarks.forget(self.collection, org_id, partition)
        await self._delete(_pin(org_id, partition))

    async def set_scope(self, org_id: str, partition: PartitionKey, record_id: str, scope: str) -> None:
        """A conversation moved: every point of its chat record takes the new scope, by filter (no key changes)."""
        if not record_id:
            raise ValueError("a scope move names the chat record")
        flt = await self._db.filter_collection(must=_pin(org_id, partition, **{MEMORY_RECORD_ID_FIELD: record_id}))
        await self._db.set_payload(self.collection, {MEMORY_SCOPE_FIELD: scope}, flt, refresh=True)

    async def _delete(self, must: dict[str, object]) -> None:
        if not await self._db.collection_exists(self.collection):
            return
        await self._db.delete_points(self.collection, await self._db.filter_collection(must=must), refresh=True)

    # -- reads -----------------------------------------------------------------------------------------------

    async def indexed(self, org_id: str, partition: PartitionKey) -> list[IndexedItem]:
        """Every point of the partition, paged to exhaustion."""
        if not await self._db.collection_exists(self.collection):
            return []
        await self._db.make_searchable(self.collection)
        flt = await self._db.filter_collection(must=_pin(org_id, partition))
        fields = [f"metadata.{k}" for k in ("itemId", "itemVersion", "embedEpoch", "memoryGeneration")]
        found: list[IndexedItem] = []
        offset: str | None = None
        while True:
            page = await self._db.scroll(self.collection, flt, _SCROLL_PAGE, offset=offset, with_payload=fields)
            for point in page.points:
                meta = (point.payload or {}).get("metadata") or {}
                if meta.get("itemId"):
                    gen = meta.get("memoryGeneration")
                    found.append(IndexedItem(str(meta["itemId"]), str(meta.get("itemVersion") or ""), str(meta.get("embedEpoch") or ""),
                                             int(gen) if isinstance(gen, (int, float, str)) and str(gen).lstrip("-").isdigit() else 0))
            offset = page.next_offset
            if not offset or not page.points:
                return found

    async def present(self, org_id: str, partition: PartitionKey, item_ids: Sequence[str], fence: Fence) -> set[str]:
        """Which of the items have their point of this epoch in the store, by id (sees writes not yet searchable)."""
        if not item_ids:
            return set()
        _pin(org_id, partition)
        by_point = {fence.point_id(base_point_id(org_id, partition, i)): i for i in item_ids}
        return {by_point[p] for p in await self._db.existing_point_ids(self.collection, list(by_point))}

    async def partitions_held(self, org_id: str) -> set[PartitionKey]:
        """Every partition the org has points in (the owner sweep's listing: the only call without a partition)."""
        if not org_id:
            raise ValueError("a memory index call names its org")
        if not await self._db.collection_exists(self.collection):
            return set()
        await self._db.make_searchable(self.collection)
        flt = await self._db.filter_collection(must={ORG_ID_FIELD: org_id})
        held: set[PartitionKey] = set()
        offset: str | None = None
        while True:
            page = await self._db.scroll(self.collection, flt, _SCROLL_PAGE, offset=offset, with_payload=[MEMORY_PARTITION_KEY_FIELD])
            for point in page.points:
                raw = ((point.payload or {}).get("metadata") or {}).get("partitionKey")
                try:
                    held.add(PartitionKey.parse(raw))
                except ValueError:
                    continue
            offset = page.next_offset
            if not offset or not page.points:
                return held
