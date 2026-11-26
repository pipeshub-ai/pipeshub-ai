"""Erasing one deleted org from the graph with the provider's own primitives, page by page.

The default body of ``IGraphDBProvider.delete_org_data_page`` and ``count_org_nodes``; a provider with a faster way
(one statement per label or table) overrides them with the same contract. Records go first, so their type documents
and edges go with them; then every other vertex collection, by ``orgId`` and, for nodes that only name their
connector, by ``connectorId``; the apps after that, and the org node last, so a page that fails leaves the org node
behind and the next page finds the rest.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.edition import extra_node_collections

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# Vertex collections in the order they are erased; RECORDS first (with their type documents), APPS and ORGS last.
# A name this build's schema does not define is skipped. A unit test keeps this list in step with ArangoDB's NODE_COLLECTIONS.
_SWEEP_ORDER = (
    "RECORDS", "BLOCKS", "RECORD_GROUPS", "SYNC_POINTS", "STAGE_STATES", "PAGE_TOKENS", "CHANNEL_HISTORY",
    "VIRTUAL_RECORD_TO_DOC_ID_MAPPING", "DRIVES", "FILES", "LINKS", "MAILS", "MESSAGES", "WEBPAGES",
    "COMMENTS", "TICKETS", "MEETINGS", "PROJECTS", "PULLREQUESTS", "PRODUCTS", "DEALS", "ARTIFACTS",
    "SQL_TABLES", "SQL_COLUMNS", "SQL_VIEWS", "CODE_FILES", "KNOWLEDGE_PUBLICATIONS",
    "AGENT_VERSIONS", "AGENT_INSTANCES", "AGENT_TEMPLATES", "AGENT_KNOWLEDGE", "AGENT_TOOLSETS",
    "AGENT_TOOLS", "AGENT_MCP_SERVERS", "AGENT_SKILL_VERSIONS", "AGENT_SKILL_CANDIDATES", "AGENT_SKILLS",
    "DOMAIN_KNOWLEDGE", "DOMAINS",
    "NAMED_ENTITIES", "VALUE_MENTIONS", "NAMED_ENTITY_PERSIST_RETRIES", "CATEGORIES", "SUBCATEGORIES1",
    "SUBCATEGORIES2", "SUBCATEGORIES3", "LANGUAGES", "TOPICS", "PEOPLE", "GROUPS", "ROLES", "TEAMS",
    "USERS", "DEPARTMENTS", "ANYONE",
)
ORG_SWEEP_COLLECTIONS: tuple[str, ...] = tuple(
    member.value for name in _SWEEP_ORDER if (member := getattr(CollectionNames, name, None)) is not None
)
_PAGE = 200


def _collections() -> list[str]:
    extra = [c for c in extra_node_collections() if c not in ORG_SWEEP_COLLECTIONS]
    return [*ORG_SWEEP_COLLECTIONS, *extra, CollectionNames.APPS.value]


def _keys(rows: list[dict[str, Any]] | None) -> list[str]:
    return [str(k) for r in rows or [] if (k := r.get("_key") or r.get("id"))]


async def _page(graph: IGraphDBProvider, collection: str, filters: dict[str, Any], limit: int) -> list[str]:
    return _keys(await graph.get_documents_paginated(
        collection, limit=limit, filters=filters, return_fields=["_key"], raise_on_error=True,
    ))


async def _app_ids(graph: IGraphDBProvider, org_id: str) -> list[str]:
    apps = await graph.get_org_apps(org_id, active_only=False, raise_on_error=True)
    return [str(i) for a in apps or [] if (i := a.get("_key") or a.get("id"))]


async def sweep_org_page(graph: IGraphDBProvider, org_id: str, budget: int) -> int:
    """Delete up to about ``budget`` nodes of the org with their edges; 0 means nothing is left, the org node included."""
    if not org_id:
        raise ValueError("sweep_org_page needs an org_id")
    removed = 0
    app_ids = await _app_ids(graph, org_id)
    # shortcut: collections without an orgId index are scanned per page; fine for a background purge of a deleted
    # org, add the indexes if a large org's purge is too slow.
    for collection in _collections():
        selectors: list[dict[str, Any]] = [{"orgId": org_id}]
        if collection != CollectionNames.APPS.value:
            selectors += [{"connectorId": app_id} for app_id in app_ids]
        for filters in selectors:
            while removed < budget:
                keys = await _page(graph, collection, filters, min(_PAGE, budget - removed))
                if not keys:
                    break
                await graph.delete_nodes_and_edges(keys, collection)
                removed += len(keys)
            if removed >= budget:
                return removed
    if removed:
        return removed
    org = await graph.get_document(org_id, CollectionNames.ORGS.value, raise_on_error=True)
    if org is None:
        return 0
    await graph.delete_nodes_and_edges([org_id], CollectionNames.ORGS.value)
    return 1


async def count_org_nodes_generic(graph: IGraphDBProvider, org_id: str) -> int:
    """Nodes still carrying the org's id, plus its org node."""
    if not org_id:
        raise ValueError("count_org_nodes needs an org_id")
    left = 0
    for collection in _collections():
        left += await graph.count_nodes_by_filters(collection, filters={"orgId": org_id})
    return left + (await graph.get_document(org_id, CollectionNames.ORGS.value, raise_on_error=True) is not None)
