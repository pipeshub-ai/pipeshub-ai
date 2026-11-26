"""One org's vector data: delete it, and count what is left.

Used by the org purge and the vector rebuild. It never touches the global
rebuild-phase key; that belongs to the rebuild.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.services.vector_db.collections import sanitize_collection_name
from app.services.vector_db.strategy import RecordContext

if TYPE_CHECKING:
    from logging import Logger

    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.services.vector_db.collection_registry import CollectionRegistry
    from app.services.vector_db.interface.vector_db import IVectorDBService


async def delete_per_org_collection(
    logger: Logger, org_id: str, registry: CollectionRegistry, vector_db: IVectorDBService
) -> None:
    """Drop the org's dedicated collection with safety validation."""
    collection_name = registry.resolve_write_collection(RecordContext(org_id=org_id))

    # Gate 2: org_id must be embedded in the collection name
    if sanitize_collection_name(org_id) not in collection_name:
        logger.warning(
            "Safety gate failed: org_id '%s' not found in resolved "
            "collection name '%s' — falling back to filtered delete",
            org_id, collection_name,
        )
        return await delete_filtered(logger, org_id, registry, vector_db)

    # Gate 3: collection must be managed
    managed = await registry.list_managed_collections(fresh=True)
    if collection_name not in {m.name for m in managed}:
        logger.warning(
            "Safety gate failed: collection '%s' not in manifest — "
            "falling back to filtered delete",
            collection_name,
        )
        return await delete_filtered(logger, org_id, registry, vector_db)

    await registry.delete_collection(collection_name)
    logger.info("Dropped per-org collection '%s' for org %s", collection_name, org_id)
    return None


async def delete_filtered(
    logger: Logger, org_id: str, registry: CollectionRegistry, vector_db: IVectorDBService
) -> None:
    """Delete org's vector points via orgId filter across all managed collections."""
    managed = await registry.list_managed_collections()
    if not managed:
        logger.info("No managed collections found for filtered delete")
        return

    filt = await vector_db.filter_collection(must={"orgId": org_id})
    for col in managed:
        await vector_db.delete_points(collection_name=col.name, filter=filt)
    logger.info(
        "Deleted vector points for org %s from %d collection(s)",
        org_id, len(managed),
    )


async def delete_org_vectors(
    logger: Logger,
    org_id: str,
    registry: CollectionRegistry,
    vector_db: IVectorDBService,
    entity_store: EntityVectorStore | None,
) -> None:
    """Records and entities of one org, whichever strategy the deployment uses."""
    if not org_id:
        raise ValueError("delete_org_vectors needs an org_id")
    # A strategy that gives the org a collection of its own names it after the org: that collection is dropped whole.
    if sanitize_collection_name(org_id) in registry.resolve_write_collection(RecordContext(org_id=org_id)):
        await delete_per_org_collection(logger, org_id, registry, vector_db)
    else:
        await delete_filtered(logger, org_id, registry, vector_db)
    # Entity collections are outside the manifest the deletes above walk.
    if entity_store is not None:
        await entity_store.delete_entities_for_org(org_id)


async def count_org_vectors(
    org_id: str,
    registry: CollectionRegistry,
    vector_db: IVectorDBService,
    entity_store: EntityVectorStore | None,
) -> int:
    """Points still carrying this org, across managed and entity collections.
    shortcut: counts at most 1000 per collection, enough to tell zero from not zero."""
    if not org_id:
        raise ValueError("count_org_vectors needs an org_id")
    # Entity points carry the explicit key; record points get the prefix added.
    targets = {col.name: "orgId" for col in await registry.list_managed_collections(fresh=True)}
    if entity_store is not None:
        entity_collection = await entity_store._existing_collection(org_id)
        if entity_collection is not None:
            targets.setdefault(entity_collection, "metadata.orgId")
    left = 0
    for name, key in targets.items():
        if not await vector_db.collection_exists(name):
            continue
        filt = await vector_db.filter_collection(must={key: org_id})
        left += len((await vector_db.scroll(name, filt, 1000, with_payload=[key])).points)
    return left
