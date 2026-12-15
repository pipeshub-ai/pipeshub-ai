"""The memory projection on an embedding-model change (MEM-V2 V1.3).

The projection is of one model. An install-wide model change drops the memory collection (its epoch moves, every partition
reads as rebuilding); a change that belongs to one org (a store with one embedding space per org, pgvector) must not touch
other orgs' memory: that org's partitions are deleted by filter, their watermarks with them, and the shared collection stays.
Either way the memory reconciler refills what was removed with the model then configured.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.org_context import spawn_detached

if TYPE_CHECKING:
    from app.modules.memory_index.index import MemoryIndex
    from app.services.vector_db.collection_registry import CollectionRegistry


async def reset_for_model_change(index: MemoryIndex, registry: CollectionRegistry, org_id: str | None, *, org_scoped: bool) -> None:
    if not org_scoped:
        # Outside the caller's org: dropping a collection is a catalog write (a jobs path under org_context.system on pgvector).
        await spawn_detached(registry.drop_memory_collections(), name="memory-index-drop")
        return
    if not org_id:
        raise ValueError("an org-scoped model change names its org")
    # Marked in progress first: until the reset finishes no pass can commit a watermark and no read is complete, so one that
    # fails part way (a delete, or the closing write itself) never leaves emptied partitions certifiable; retrying it finishes it.
    await index.begin_reset(org_id)
    for partition in sorted(await index.partitions_held(org_id), key=str):
        await index.delete_partition(org_id, partition)
    # A new generation again: a pass that began during the deletes holds the in-progress one, which no commit accepts.
    await index.finish_reset(org_id)
