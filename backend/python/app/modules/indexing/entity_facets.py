"""The facets of a record or record group entity point, read from the graph.

A point carries its record's ``recordType`` and, for a ticket, the item type its
Ticket node stores, or its group's ``groupType`` (``EntityRecord.facets``), so
entity search can ask for the kinds a domain pack declares
(``app.modules.record_index.packs.KindRule``) without reading every hit's node.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.models.entities import facet_value
from app.services.graph_db.entity_index_queries import ENTITY_FACETS_STATE_FIELD

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# Bump when the facets a point carries change, so every app's backfill runs again.
ENTITY_FACETS_VERSION = 1
ENTITY_FACETS_MARKER = f"f{ENTITY_FACETS_VERSION}"


class EntityFacetsState:
    """Field names on an app document for its facet backfill."""

    STATE = ENTITY_FACETS_STATE_FIELD
    PHASE = "entityFacetsPhase"
    AFTER_KEY = "entityFacetsAfterKey"
    ERRORS = "entityFacetsErrors"
    # Given up after repeated errors: no longer picked, never counted complete.
    EXHAUSTED = "entityFacetsExhausted"


def facets_complete(app: dict[str, Any] | None) -> bool:
    """Whether every point of the app carries its facets, so a search may
    filter on them; until then a search must not."""
    return bool(app) and app.get(EntityFacetsState.STATE) == ENTITY_FACETS_MARKER and not app.get(
        EntityFacetsState.EXHAUSTED,
    )


# Records whose item type lives on the Ticket node they are of.
ITEM_TYPED_RECORD_TYPES: frozenset[str] = frozenset({"TICKET", "CASE"})


def has_item_type(record_type: object) -> bool:
    return facet_value(record_type) in ITEM_TYPED_RECORD_TYPES


async def item_types_of(graph: IGraphDBProvider, record_ids: Iterable[str]) -> dict[str, str]:
    """The stored item type of each record's Ticket node, by record id; a
    record without one is left out. Raises when the graph cannot be read: a
    point written without the type it has would lose it."""
    ids = sorted({i for i in record_ids if i})
    if not ids:
        return {}
    rows = await graph.get_nodes_by_field_in(
        CollectionNames.TICKETS.value, "id", ids, return_fields=["id", "type"], raise_on_error=True,
    )
    found: dict[str, str] = {}
    for row in rows or []:
        key: Any = row.get("id") or row.get("_key")
        item_type = facet_value(row.get("type"))
        if isinstance(key, str) and key and item_type:
            found[key] = item_type
    return found


__all__ = [
    "ENTITY_FACETS_MARKER", "ENTITY_FACETS_VERSION", "ITEM_TYPED_RECORD_TYPES", "EntityFacetsState", "facets_complete",
    "has_item_type", "item_types_of",
]
