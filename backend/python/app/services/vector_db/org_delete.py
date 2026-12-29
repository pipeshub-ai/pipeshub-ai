"""One org's vector data: delete it, and count what is left.

Used by the org purge, the vector rebuild and the memory index's hourly round. It never touches the global
rebuild-phase key; that belongs to the rebuild.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.services.vector_db.collections import (
    FIXED_NAME_TYPES,
    CollectionType,
    sanitize_collection_name,
)
from app.services.vector_db.const.const import VECTOR_DB_ENTITIES_COLLECTION_NAME
from app.services.vector_db.strategy import IncompleteCollectionContext, RecordContext

if TYPE_CHECKING:
    from collections.abc import Sequence
    from logging import Logger

    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.services.vector_db.collection_manifest import ManagedCollection
    from app.services.vector_db.collection_registry import CollectionRegistry
    from app.services.vector_db.interface.vector_db import IVectorDBService

# The payload key of the org on an entity point; a record point carries ``orgId``.
_ENTITY_ORG_KEY = "metadata.orgId"


def org_collections(org_id: str, registry: CollectionRegistry, managed: Sequence[ManagedCollection]) -> list[str]:
    """Of ``managed``, the collections that can hold ``org_id``'s points (the strategy's ``collections_by_org`` for each
    collection type), so an org's erase reads and deletes in no other org's collection. A collection of a type the
    strategy does not know is kept."""
    names: set[str] = set()
    for collection_type in {m.collection_type for m in managed}:
        try:
            known = CollectionType(collection_type)
        except ValueError:
            names.update(m.name for m in managed if m.collection_type == collection_type)
            continue
        names.update(registry.strategy.collections_by_org([org_id], known, managed).get(org_id, ()))
    return sorted(names)


async def _entity_collection(
    org_id: str, vector_db: IVectorDBService, entity_store: EntityVectorStore | None,
) -> str | None:
    """The collection with the org's entity points, None when it does not exist. A service with no entity store of its
    own (it never embeds entities) reads the shared one, which the indexing service writes every org's points to."""
    if entity_store is not None:
        return await entity_store.existing_collection(org_id)
    if await vector_db.collection_exists(VECTOR_DB_ENTITIES_COLLECTION_NAME):
        return VECTOR_DB_ENTITIES_COLLECTION_NAME
    return None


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
    managed = await registry.list_managed_collections(fresh=True, strict=True)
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


async def _collections_of_types(
    org_id: str, registry: CollectionRegistry, types: frozenset[CollectionType] | None,
) -> list[str]:
    managed = await registry.list_managed_collections(fresh=True, strict=True)
    if types is not None:
        managed = [m for m in managed if m.collection_type in {t.value for t in types}]
    return org_collections(org_id, registry, managed)


async def count_filtered(
    org_id: str, registry: CollectionRegistry, vector_db: IVectorDBService, *, types: frozenset[CollectionType],
) -> int:
    """How many points ``delete_filtered`` with these ``types`` would delete, writes not yet searchable included. Raises when
    the store cannot count them all."""
    if not org_id:
        raise ValueError("count_filtered needs an org_id")
    filt = await vector_db.filter_collection(must={"orgId": org_id})
    left = 0
    for name in await _collections_of_types(org_id, registry, types):
        if await vector_db.collection_exists(name):
            await vector_db.make_searchable(name)
            left += await vector_db.count_points(name, filt)
    return left


async def delete_filtered(
    logger: Logger, org_id: str, registry: CollectionRegistry, vector_db: IVectorDBService,
    *, types: frozenset[CollectionType] | None = None,
) -> None:
    """Delete the org's vector points via an orgId filter in every managed collection that can hold them (of ``types`` only, when given)."""
    names = await _collections_of_types(org_id, registry, types)
    if not names:
        logger.info("No managed collections found for filtered delete")
        return

    filt = await vector_db.filter_collection(must={"orgId": org_id})
    for name in names:
        await vector_db.delete_points(collection_name=name, filter=filt)
    logger.info("Deleted vector points for org %s from %s", org_id, names)


async def delete_org_vectors(
    logger: Logger,
    org_id: str,
    registry: CollectionRegistry,
    vector_db: IVectorDBService,
    entity_store: EntityVectorStore | None,
) -> None:
    """Records, entities and record index documents of one org, whichever strategy the deployment uses."""
    if not org_id:
        raise ValueError("delete_org_vectors needs an org_id")
    # A strategy that gives the org a collection of its own names it after the org: that collection is dropped whole.
    # One that needs more than the org to name a collection (per connector type) keeps the org's points in shared ones.
    try:
        own = sanitize_collection_name(org_id) in registry.resolve_write_collection(RecordContext(org_id=org_id))
    except IncompleteCollectionContext:
        own = False
    if own:
        await delete_per_org_collection(logger, org_id, registry, vector_db)
        # A collection named by its type alone (memory) is shared by every org whatever the records strategy: the org's points go by filter.
        await delete_filtered(logger, org_id, registry, vector_db, types=FIXED_NAME_TYPES)
    else:
        await delete_filtered(logger, org_id, registry, vector_db)
    # The record index is outside the manifest too (one collection for every org, keyed by orgId).
    if (index := vector_db.record_index()) is not None:
        outcome = await index.delete_org(org_id)
        if not outcome.completed:
            raise RuntimeError(f"record index delete for org {org_id} not completed ({outcome.status})")
        logger.info("Deleted record index documents for org %s", org_id)
    # The record index's document v2 collection, which the projector writes, is apart from the one above.
    if (writer := vector_db.record_index_writer()) is not None:
        await writer.purge(org_id, None)
    # Entity collections are outside the manifest the deletes above walk. Every entity point of the org goes, also one
    # whose connector is not one of the org's apps, which no connector delete reaches.
    if entity_store is not None:
        await entity_store.delete_entities_for_org(org_id)
    elif (entities := await _entity_collection(org_id, vector_db, None)) is not None:
        await vector_db.delete_points(
            collection_name=entities, filter=await vector_db.filter_collection(must={_ENTITY_ORG_KEY: org_id}),
        )
        logger.info("Deleted all entity vectors for org %s", org_id)


async def count_org_vectors(
    org_id: str,
    registry: CollectionRegistry,
    vector_db: IVectorDBService,
    entity_store: EntityVectorStore | None,
) -> int:
    """Points still carrying this org, across managed and entity collections and the record index.
    shortcut: counts at most 1000 per collection, enough to tell zero from not zero."""
    if not org_id:
        raise ValueError("count_org_vectors needs an org_id")
    # Entity points carry the explicit key; record points get the prefix added.
    targets = dict.fromkeys(org_collections(org_id, registry, await registry.list_managed_collections(fresh=True, strict=True)), "orgId")
    entity_collection = await _entity_collection(org_id, vector_db, entity_store)
    if entity_collection is not None:
        targets.setdefault(entity_collection, _ENTITY_ORG_KEY)
    left = 0
    for name, key in targets.items():
        if not await vector_db.collection_exists(name):
            continue
        filt = await vector_db.filter_collection(must={key: org_id})
        left += len((await vector_db.scroll(name, filt, 1000, with_payload=[key])).points)
    if (index := vector_db.record_index()) is not None:
        left += await index.count_org(org_id)
    # The document v2 collection the projector writes: delete_org_vectors purges it, so a residue there counts too.
    if (writer := vector_db.record_index_writer()) is not None and await writer.holds_any(org_id, None):
        left += 1
    return left
