"""Erasing one deleted org from the graph with the provider's own primitives, page by page.

The default body of ``IGraphDBProvider.delete_org_data_page`` and ``count_org_nodes``; a provider with a faster way
(one statement per partition) overrides them with the same contract (``tests/cleanup_contract``). The org's nodes, in
every vertex collection the store has (``list_node_collections``): those that carry its id, those that only name one
of its connectors, and its external organisations; a record goes with its type documents and every node with its
edges. First the agents and templates its users created (they need not carry the org id, and once the users are gone
nothing leads to them), each agent with the parts only it links to; then records, then every other collection, the
apps after that and the org node last, so a page that fails leaves the org node behind and the next page finds the rest.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.conditions import IS_NULL, Cond, EdgeSpec
from app.services.graph_db.deletion_log import SCOPE_ORG
from app.services.graph_db.record_history import PURGE_PAGE as HISTORY_PURGE_PAGE
from app.services.graph_db.record_history import SCOPE_ORG as HISTORY_SCOPE_ORG

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

RECORDS, APPS, ORGS = CollectionNames.RECORDS.value, CollectionNames.APPS.value, CollectionNames.ORGS.value
USERS, AGENTS = CollectionNames.USERS.value, CollectionNames.AGENT_INSTANCES.value
_PAGE = 200
_COUNT_PAGE = 1000
_FIELD_IN_CHUNK = 500
_NO_ORG = (Cond("orgId", IS_NULL),)
#: Nodes the org owns through the user who created them (``createdBy``: the user's graph key, or its user id).
_CREATOR_OWNED = (AGENTS, CollectionNames.AGENT_TEMPLATES.value)
#: An agent's parts, reached over its own edges: each goes once no edge into it is left, as an agent's own delete does.
_AGENT_PARTS = (
    (CollectionNames.AGENT_HAS_KNOWLEDGE.value, CollectionNames.AGENT_KNOWLEDGE.value),
    (CollectionNames.AGENT_HAS_TOOLSET.value, CollectionNames.AGENT_TOOLSETS.value),
    (CollectionNames.AGENT_HAS_MCP_SERVER.value, CollectionNames.AGENT_MCP_SERVERS.value),
)
_PART_PARTS = {
    CollectionNames.AGENT_TOOLSETS.value: (CollectionNames.TOOLSET_HAS_TOOL.value, CollectionNames.AGENT_TOOLS.value),
    CollectionNames.AGENT_MCP_SERVERS.value: (CollectionNames.MCP_SERVER_HAS_TOOL.value, CollectionNames.AGENT_TOOLS.value),
}
_NO_EDGE_IN = (EdgeSpec(None, "in"),)


def _keys(rows: list[dict[str, Any]] | None) -> list[str]:
    return [str(k) for r in rows or [] if (k := r.get("_key") or r.get("id"))]


async def _app_ids(graph: IGraphDBProvider, org_id: str) -> list[str]:
    apps = await graph.get_org_apps(org_id, active_only=False, raise_on_error=True)
    found = {str(i) for a in apps or [] if (i := a.get("_key") or a.get("id"))}
    # An app whose org link is gone still names the org.
    found |= set(_keys(await graph.get_nodes_by_filters(APPS, {"orgId": org_id}, raise_on_error=True)))
    return sorted(found)


async def _plan(graph: IGraphDBProvider, org_id: str) -> list[tuple[str, dict[str, Any], tuple[Cond, ...]]]:
    """``(collection, page filters, page conditions)`` in the order they are erased."""
    app_ids = await _app_ids(graph, org_id)
    collections = [c for c in await graph.list_node_collections() if c not in (APPS, ORGS)]
    collections.sort(key=lambda c: c != RECORDS)
    plan: list[tuple[str, dict[str, Any], tuple[Cond, ...]]] = []
    for collection in collections:
        plan.append((collection, {"orgId": org_id}, ()))
        plan += [(collection, {"connectorId": app_id}, _NO_ORG) for app_id in app_ids]
    plan.append((APPS, {"orgId": org_id}, ()))
    plan.append((ORGS, {"parentOrgId": org_id}, ()))
    return plan


async def _creator_owned(graph: IGraphDBProvider, org_id: str, collections: list[str]) -> list[tuple[str, list[str], int]]:
    """``(collection, keys, how many carry no org id)`` of the agents and templates the org's users created that carry no
    other org's id."""
    users = await graph.get_nodes_by_filters(USERS, {"orgId": org_id}, raise_on_error=True) if USERS in collections else []
    creators = sorted({str(v) for u in users or [] for v in (u.get("_key") or u.get("id"), u.get("userId")) if v})
    owned: list[tuple[str, list[str], int]] = []
    for collection in (c for c in _CREATOR_OWNED if c in collections):
        orgs: dict[str, Any] = {}
        for i in range(0, len(creators), _FIELD_IN_CHUNK):
            rows = await graph.get_nodes_by_field_in(
                collection, "createdBy", creators[i:i + _FIELD_IN_CHUNK], return_fields=["_key", "orgId"], raise_on_error=True,
            )
            orgs.update({k: r.get("orgId") for r in rows or [] if (k := str(r.get("_key") or r.get("id") or ""))})
        keys = sorted(k for k, o in orgs.items() if o in (None, org_id))
        if keys:
            owned.append((collection, keys, sum(1 for k in keys if orgs[k] is None)))
    return owned


async def _neighbors(graph: IGraphDBProvider, collection: str, keys: list[str], edge: str, target: str) -> list[str]:
    found = await graph.edge_neighbors(collection, keys, match=EdgeSpec(edge, "out", target))
    return sorted({t.partition("/")[2] for targets in found.values() for t in targets if t.startswith(f"{target}/")})


async def _agent_parts(graph: IGraphDBProvider, keys: list[str], collections: list[str]) -> list[tuple[str, list[str]]]:
    """The parts of these agents, in the order they can go: what the agents link to, then what those link to."""
    first: list[tuple[str, list[str]]] = []
    second: list[tuple[str, list[str]]] = []
    for edge, target in _AGENT_PARTS:
        if target not in collections or not (parts := await _neighbors(graph, AGENTS, keys, edge, target)):
            continue
        first.append((target, parts))
        nested = _PART_PARTS.get(target)
        if nested and nested[1] in collections and (tools := await _neighbors(graph, target, parts, *nested)):
            second.append((nested[1], tools))
    return first + second


async def _sweep_creator_owned(graph: IGraphDBProvider, org_id: str, collections: list[str], budget: int) -> int:
    removed = 0
    for collection, owned, _ in await _creator_owned(graph, org_id, collections):
        left = owned
        while left:
            if removed >= budget:
                return removed
            size = min(_PAGE, budget - removed)
            chunk, left = left[:size], left[size:]
            # Read before the agents go: their edges are how the parts are found.
            parts = await _agent_parts(graph, chunk, collections) if collection == AGENTS else []
            await graph.delete_nodes_and_edges(chunk, collection)
            removed += len(chunk)
            for part_collection, part_keys in parts:
                removed += len(await graph.delete_nodes_if(part_collection, part_keys, unless_edges=_NO_EDGE_IN))
    return removed


async def _page(graph: IGraphDBProvider, collection: str, filters: dict[str, Any], conditions: tuple[Cond, ...],
                limit: int, after: str | None = None) -> list[str]:
    return _keys(await graph.get_documents_paginated(
        collection, limit=limit, filters=filters, conditions=conditions, return_fields=["_key"], raise_on_error=True,
        sort_field="_key" if after is not None else None, after_key=after,
    ))


async def purge_org_histories(graph: IGraphDBProvider, org_id: str) -> int:
    """Remove every record history document of the org, page by page: the last step of its erase, once its records are gone."""
    total = 0
    while (removed := await graph.purge_record_histories(org_id, HISTORY_SCOPE_ORG, limit=HISTORY_PURGE_PAGE)) > 0:
        total += removed
    return total


async def sweep_org_page(graph: IGraphDBProvider, org_id: str, budget: int) -> int:
    """Delete up to about ``budget`` nodes of the org with their edges; 0 means nothing is left, the org node included."""
    if not org_id:
        raise ValueError("sweep_org_page needs an org_id")
    # written before the page deletes: a reader that drops the org's index on this row covers every node removed after it
    await graph.log_scope_deletion(org_id, SCOPE_ORG)
    removed = await _sweep_creator_owned(graph, org_id, await graph.list_node_collections(), budget)
    if removed >= budget:
        return removed
    for collection, filters, conditions in await _plan(graph, org_id):
        while removed < budget:
            keys = [k for k in await _page(graph, collection, filters, conditions, min(_PAGE, budget - removed))
                    if not (collection == ORGS and k == org_id)]
            if not keys:
                break
            if collection == APPS:
                for app_id in keys:
                    await graph.kh_scope_forget(app_id)
            await graph.delete_nodes_and_edges(keys, collection)
            removed += len(keys)
        if removed >= budget:
            return removed
    if removed:
        return removed
    if await graph.get_document(org_id, ORGS, raise_on_error=True) is None:
        # the org is gone, and its vectors with it (org_purge): nothing is left for a reader of its rows to drop
        await graph.purge_deletion_log(org_id)
        await purge_org_histories(graph, org_id)
        return 0
    await graph.delete_nodes_and_edges([org_id], ORGS)
    return 1


async def _all_keys(graph: IGraphDBProvider, collection: str, filters: dict[str, Any], conditions: tuple[Cond, ...]) -> list[str]:
    keys: list[str] = []
    after = ""
    while True:
        page = await _page(graph, collection, filters, conditions, _COUNT_PAGE, after)
        keys += page
        if len(page) < _COUNT_PAGE:
            return keys
        after = page[-1]


async def count_org_nodes_generic(graph: IGraphDBProvider, org_id: str) -> int:
    """The nodes ``sweep_org_page`` still has to remove: the org's nodes (no edge), its org node included, the agents and
    templates its users created, and the type documents without an org id of its records that only name a connector."""
    if not org_id:
        raise ValueError("count_org_nodes needs an org_id")
    # One that also carries the org id is counted below.
    left = sum(n for _, _, n in await _creator_owned(graph, org_id, await graph.list_node_collections()))
    for collection, filters, conditions in await _plan(graph, org_id):
        if conditions:
            keys = await _all_keys(graph, collection, filters, conditions)
            left += len(keys)
            if collection == RECORDS and keys:
                left += await _typed_without_org(graph, keys)
        else:
            left += await graph.count_nodes_by_filters(collection, filters=filters)
    return left + (await graph.get_document(org_id, ORGS, raise_on_error=True) is not None)


async def _typed_without_org(graph: IGraphDBProvider, record_keys: list[str]) -> int:
    """Type documents without an org id of these records: they name neither the org nor a connector, and go with them."""
    types = await graph.edge_neighbors(RECORDS, record_keys, match=EdgeSpec(CollectionNames.IS_OF_TYPE.value, "out"))
    by_collection: dict[str, set[str]] = {}
    for targets in types.values():
        for target in targets:
            collection, _, key = target.partition("/")
            by_collection.setdefault(collection, set()).add(key)
    n = 0
    for collection, keys in by_collection.items():
        rows = await graph.get_nodes_by_field_in(collection, "_key", sorted(keys), return_fields=["_key", "orgId"],
                                                 raise_on_error=True)
        n += sum(1 for r in rows or [] if r.get("orgId") is None)
    return n
