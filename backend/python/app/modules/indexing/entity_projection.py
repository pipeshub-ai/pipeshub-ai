"""Project taxonomy nodes, people and named entities of one org into the entity
index, with membership read from the graph. Shared by the background rebuild
(``entity_index_rebuild``) and taxonomy consolidation
(``app.modules.entity_resolution.consolidation``), so a node is written the
same way whichever of them touched it last.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.models.entities import EntityRecord, EntityType, EntityTypeCategory
from app.modules.entity_resolution.models import KINDS_BY_COLLECTION
from app.modules.entity_resolution.organizations import searchable_organizations
from app.modules.named_entities.domain.kinds import gets_vector_point
from app.modules.retrieval.person_identity import is_address
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider


# Written as the index path writes them (EntityRecord.for_linked).
_LINKED_TYPES = frozenset({EntityType.PERSON, EntityType.ORGANIZATION})


def taxonomy_entity_type(collection: str) -> tuple[EntityType, str | None]:
    """The entity type and subcategory level of points from ``collection``."""
    if collection == CollectionNames.DEPARTMENTS.value:
        return EntityType.DEPARTMENT, None
    if collection in (CollectionNames.USERS.value, CollectionNames.PEOPLE.value):
        return EntityType.PERSON, None
    if collection == CollectionNames.ORGS.value:
        return EntityType.ORGANIZATION, None
    if collection == CollectionNames.NAMED_ENTITIES.value:
        return EntityType.NAMED_ENTITY, None
    kind = KINDS_BY_COLLECTION.get(collection)
    if kind is None:
        raise ValueError(f"{collection!r} is not a taxonomy collection")
    return kind.entity_type, kind.level


async def project_taxonomy_nodes(
    *,
    graph: IGraphDBProvider,
    store: EntityVectorStore,
    org_id: str,
    collection: str,
    rows: list[dict],
    logger: Logger,
    before_write: Callable[[], Awaitable[None]] | None = None,
) -> int:
    """Write points for ``rows`` (``{"_key"|"id", "name", "aliases"}``; named
    entities ``{"_key", "name", "kind", "mergedInto"}``) that
    some record of ``org_id`` reaches, and delete the points of those none
    reaches. Membership comes from the graph and replaces what a point holds.

    ``before_write`` runs before the first write: after the membership read,
    and before a named-entity page's cleanup deletes. It may raise to abandon
    the page. Returns how many nodes failed.
    """
    entity_type, level = taxonomy_entity_type(collection)
    nodes = {
        key: row for row in rows
        if (key := _key_of(row)) and isinstance(row.get("name"), str) and row["name"].strip()
        # A ``person`` node is not named by an address in the index: it gets no point.
        and not (collection == CollectionNames.PEOPLE.value and is_address(row["name"]))
    }
    failed = 0
    if entity_type is EntityType.NAMED_ENTITY:
        failed += await _delete_pointless_named_entities(store, org_id, nodes, logger, before_write)
    if not nodes:
        return failed
    try:
        membership = await graph.get_taxonomy_entity_membership(
            [{"id": key, "type": entity_type.value} for key in nodes], org_id,
        )
        # An organisation only extraction knows needs enough records naming it.
        searchable = (
            await searchable_organizations(graph, org_id, list(nodes))
            if entity_type is EntityType.ORGANIZATION else set(nodes)
        )
    except Exception:
        logger.warning(
            "entity_projection: membership lookup failed | org=%s collection=%s nodes=%d",
            org_id, collection, len(nodes), exc_info=True,
        )
        return failed + len(nodes)
    if before_write is not None:
        await before_write()

    entities, unreached, unnamed = [], [], []
    for key, row in nodes.items():
        reach = membership.get((entity_type.value, key)) or {}
        connector_ids = [c for c in reach.get("connectorIds") or [] if c]
        if not connector_ids:
            unreached.append(key)
            continue
        if key not in searchable:
            unnamed.append(key)
            continue
        record_group_ids = [g for g in reach.get("recordGroupIds") or [] if g]
        linked = None
        if entity_type is EntityType.NAMED_ENTITY:
            linked = EntityRecord.for_named_entity(key, row["name"], org_id, row["kind"], None, None)
        elif entity_type in _LINKED_TYPES:
            linked = EntityRecord.for_linked(entity_type, key, row["name"], org_id, None, None)
        if linked is not None:
            entities.append(linked.model_copy(update={
                "connector_ids": connector_ids, "record_group_ids": record_group_ids,
            }))
            continue
        entities.append(EntityRecord(
            entity_id=key, entity_type=entity_type, name=row["name"], org_id=org_id,
            aliases=[str(a) for a in row.get("aliases") or [] if a], level=level,
            connector_ids=connector_ids,
            record_group_ids=record_group_ids,
            type_category=EntityTypeCategory.GENERIC_SCHEMA_FREE,
        ))
    if entities:
        # The graph is the source of membership, so it replaces what the
        # point holds (repairing lost updates). A record indexed between the
        # read and this write can lose its connector here until it is next
        # indexed; search only narrows, and every hit is re-checked.
        failed += (await store.upsert_entities_batch(entities, merge_membership=False)).failed
    if unreached:
        try:
            # Re-read: a record linked to the node since the first read has
            # had its point written by indexing, which must survive.
            again = await graph.get_taxonomy_entity_membership(
                [{"id": key, "type": entity_type.value} for key in unreached], org_id,
            )
            unreached = [
                key for key in unreached
                if not (again.get((entity_type.value, key)) or {}).get("connectorIds")
            ]
            await store.delete_entities(org_id, entity_type.value, unreached)
        except Exception:
            logger.warning(
                "entity_projection: delete of unreached nodes failed | org=%s collection=%s n=%d",
                org_id, collection, len(unreached), exc_info=True,
            )
            failed += len(unreached)
    if unnamed:
        try:
            # Re-read, as above: a record naming it since may have made it searchable.
            again = await searchable_organizations(graph, org_id, unnamed)
            await store.delete_entities(org_id, entity_type.value, [k for k in unnamed if k not in again])
        except Exception:
            logger.warning(
                "entity_projection: delete of rarely named organisations failed | org=%s n=%d",
                org_id, len(unnamed), exc_info=True,
            )
            failed += len(unnamed)
    return failed


async def _delete_pointless_named_entities(
    store: EntityVectorStore, org_id: str, nodes: dict[str, dict], logger: Logger,
    before_write: Callable[[], Awaitable[None]] | None,
) -> int:
    """Take the merged, personal and non-embeddable named entities out of ``nodes``
    and delete their points by id: the row says so, so no graph read. Such a point
    may be from an older release, or the duplicate path's. ``before_write`` runs
    before the delete, as before any other write of the page. Returns how many failed."""
    pointless = [key for key, row in nodes.items() if not gets_vector_point(row.get("kind") or "", row.get("mergedInto"))]
    for key in pointless:
        del nodes[key]
    if not pointless:
        return 0
    if before_write is not None:
        await before_write()
    try:
        await store.delete_entities(org_id, EntityType.NAMED_ENTITY.value, pointless)
    except Exception as exc:
        log_failure(
            logger, "entity_projection.named_cleanup_failed", exc,
            include_error_text=False, org_id=org_id, count=len(pointless),
        )
        return len(pointless)
    return 0


def _key_of(row: dict) -> str | None:
    key = row.get("_key") or row.get("id")
    return key if isinstance(key, str) and key else None


__all__ = ["project_taxonomy_nodes", "taxonomy_entity_type"]
