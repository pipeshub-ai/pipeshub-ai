"""The knowledge graph's reads, composed from reads every graph store implements.

A row is ``{fromKind, fromId, toKind, toId, type}``, with ``label``/``fromLabel``
(the name of that end), ``userName`` or ``extractedNames`` where known. None of
these reads decides access: ``KnowledgeVisibilityPolicy`` does.
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    CollectionNames,
    EntityRelations,
    RecordRelations,
)
from app.modules.retrieval.entity_permissions import (
    list_accessible_entity_records,
    list_accessible_person_records,
    probe_permitted_entities,
)
from app.services.graph_db.common.push_door import is_custom_source
from app.services.graph_db.taxonomy import TaxonomyLink

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterable

    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_TAXONOMY_KIND = {
    CollectionNames.DEPARTMENTS.value: "department",
    CollectionNames.CATEGORIES.value: "category",
    CollectionNames.SUBCATEGORIES1.value: "subcategory",
    CollectionNames.SUBCATEGORIES2.value: "subcategory",
    CollectionNames.SUBCATEGORIES3.value: "subcategory",
    CollectionNames.TOPICS.value: "topic",
    CollectionNames.LANGUAGES.value: "language",
}
_TAXONOMY_EDGE = {
    "department": "belongsToDepartment",
    "category": "belongsToCategory",
    "subcategory": "belongsToCategory",
    "topic": "belongsToTopic",
    "language": "belongsToLanguage",
    "named_entity": "mentionsEntity",
}
_HIERARCHY = CollectionNames.INTER_CATEGORY_RELATIONS.value
_HIERARCHY_COLLECTIONS = {
    "category": (CollectionNames.CATEGORIES.value,),
    "subcategory": (CollectionNames.SUBCATEGORIES1.value, CollectionNames.SUBCATEGORIES2.value,
                    CollectionNames.SUBCATEGORIES3.value),
}
_PEOPLE = frozenset(r.value for r in EntityRelations)
_GRANTEE_KIND = {"users": "user", "teams": "team", "groups": "group", "roles": "role", "organizations": "organization"}
_NODE_COLLECTION = {
    "record": CollectionNames.RECORDS.value,
    "record_group": CollectionNames.RECORD_GROUPS.value,
    "app": CollectionNames.APPS.value,
}
# The most record relations a store read keeps per record and direction.
RELATION_CAP = 200
# The most records listed under one topic, entity or person.
_LIST_CAP = 100
_INHERIT_HOPS = 8
_FANOUT = 8


def _row(from_kind: str, from_id: str, to_kind: str, to_id: str, edge_type: str, **extra: object) -> dict:
    return {"fromKind": from_kind, "fromId": str(from_id), "toKind": to_kind, "toId": str(to_id), "type": edge_type, **extra}


def _end(edge: dict, side: str) -> tuple[str, str]:
    """``(collection, id)`` of an edge's ``from`` or ``to`` end. Neo4j's incoming reads name them in two fields."""
    ref = edge.get(f"_{side}") or f"{edge.get(f'{side}_collection') or ''}/{edge.get(f'{side}_id') or ''}"
    coll, _, ident = str(ref).partition("/")
    return coll, ident


async def _gather(jobs: Iterable[Awaitable[Any]]) -> list[Any]:
    gate = asyncio.Semaphore(_FANOUT)

    async def run(job: Awaitable[Any]) -> Any:  # noqa: ANN401
        async with gate:
            return await job

    return await asyncio.gather(*(run(job) for job in jobs))


async def record_rows(graph: IGraphDBProvider, org_id: str, record_ids: list[str]) -> list[dict]:
    """Every hop from the records: other records, named entities, taxonomy and people."""
    relations, mentions, links, people = await asyncio.gather(
        graph.get_node_relations_batch(record_ids, [r.value for r in RecordRelations], limit_per_direction=RELATION_CAP),
        graph.get_named_entity_mentions_from_records(org_id, record_ids),
        graph.get_record_taxonomy_links(record_ids, include_departments=True),
        people_rows(graph, org_id, record_ids),
    )
    rows: list[dict] = []
    for rid, sides in (relations or {}).items():
        for side in ("parents", "children"):
            for edge in (sides or {}).get(side) or []:
                other = edge.get("record_id") or edge.get("id")
                if not other:
                    continue
                src, dst = (rid, other) if side == "parents" else (other, rid)
                rows.append(_row("record", src, "record", dst, edge.get("relationType") or "RELATED"))
    rows.extend(
        _row("record", m["recordId"], "named_entity", m["entityId"], "mentionsEntity",
             extractedNames=list(m.get("extractedNames") or []))
        for m in mentions or [] if m.get("recordId") and m.get("entityId")
    )
    rows.extend(_taxonomy_rows(links))
    rows.extend(people)
    return rows


def _taxonomy_rows(links: list[dict] | None) -> list[dict]:
    rows: list[dict] = []
    for link in links or []:
        kind = _TAXONOMY_KIND.get(link.get("collection"))
        if not kind or not link.get("recordId") or not link.get("entityId"):
            continue
        # A topic's name is the spelling on this record. A department is the organisation's own list.
        parsed = TaxonomyLink.from_row(link)
        label = parsed.spelling if parsed else link.get("name")
        rows.append(_row("record", link["recordId"], kind, link["entityId"], _TAXONOMY_EDGE[kind], label=label))
    return rows


async def people_rows(graph: IGraphDBProvider, org_id: str, record_ids: list[str]) -> list[dict]:
    """The organisation's users each record links to (author, assignee, mentioned...)."""

    async def one(rid: str) -> list[dict]:
        names = {str(p["id"]): p.get("name") for p in await graph.get_record_people(rid, org_id) or []}
        if not names:
            return []
        ref, edges = f"{CollectionNames.RECORDS.value}/{rid}", CollectionNames.ENTITY_RELATIONS.value
        out, back = await asyncio.gather(
            graph.get_edges_from_node(ref, edges, raise_on_error=True),
            graph.get_edges_to_node(ref, edges, raise_on_error=True),
        )
        rows: list[dict] = []
        for edge, (coll, ident) in [(e, _end(e, "to")) for e in out or []] + [(e, _end(e, "from")) for e in back or []]:
            if coll == CollectionNames.USERS.value and ident in names and edge.get("edgeType") in _PEOPLE:
                rows.append(_row("record", rid, "user", ident, edge["edgeType"], userName=names[ident]))
        return rows

    return [row for rows in await _gather(one(rid) for rid in record_ids) for row in rows]


async def entity_rows(
    graph: IGraphDBProvider, context: EntityAccessContext, org_id: str, kind: str, ident: str, limit: int,
) -> tuple[list[dict], bool]:
    """The records the caller can read under one topic, category or named entity, and whether there are more."""
    page = await list_accessible_entity_records(
        graph, context, entity_id=ident, entity_type=kind, limit=max(1, min(limit, _LIST_CAP)),
    )
    ids = [str(r["_key"]) for r in page.records if r.get("_key")]
    more = page.next_offset is not None or page.capped
    if not ids:
        return [], more
    if kind == "named_entity":
        found = await graph.get_named_entity_mentions_from_records(org_id, ids)
        names = {m["recordId"]: list(m.get("extractedNames") or []) for m in found or [] if m.get("entityId") == ident}
        return [_row("record", rid, kind, ident, "mentionsEntity", extractedNames=names.get(rid, [])) for rid in ids], more
    labels = await _spellings(graph, ids, ident)
    return [_row("record", rid, kind, ident, _TAXONOMY_EDGE[kind], label=labels.get(rid)) for rid in ids], more


async def _spellings(graph: IGraphDBProvider, record_ids: list[str], entity_id: str) -> dict[str, str]:
    """How each of the records spells the taxonomy node."""
    links = await graph.get_record_taxonomy_links(record_ids, include_departments=True)
    return {r["fromId"]: r["label"] for r in _taxonomy_rows(links) if r["toId"] == entity_id and r.get("label")}


async def hierarchy_rows(graph: IGraphDBProvider, context: EntityAccessContext, kind: str, ident: str) -> list[dict]:
    """A category's or subcategory's parent and children, child to parent, as far as the caller can read under them."""
    edges: list[tuple[str, str, str, str]] = []
    for coll in _HIERARCHY_COLLECTIONS.get(kind, ()):
        up, down = await asyncio.gather(
            graph.get_edges_from_node(f"{coll}/{ident}", _HIERARCHY, raise_on_error=True),
            graph.get_edges_to_node(f"{coll}/{ident}", _HIERARCHY, raise_on_error=True),
        )
        for edge in up or []:
            parent_coll, parent = _end(edge, "to")
            if parent_coll in _TAXONOMY_KIND:
                edges.append((kind, ident, _TAXONOMY_KIND[parent_coll], parent))
        for edge in down or []:
            child_coll, child = _end(edge, "from")
            if child_coll in _TAXONOMY_KIND:
                edges.append((_TAXONOMY_KIND[child_coll], child, kind, ident))
    if not edges:
        return []
    neighbours = list(dict.fromkeys((i, k) for c_kind, c, p_kind, p in edges for k, i in ((c_kind, c), (p_kind, p))))
    probe = await probe_permitted_entities(graph, context, neighbours)
    labels: dict[str, str] = {}
    for entity_id, found in probe.permitted.items():
        names = await _spellings(graph, [str(r["_key"]) for r in found.records if r.get("_key")], entity_id)
        if names:
            labels[entity_id] = next(iter(names.values()))
    return [
        _row(c_kind, c, p_kind, p, _HIERARCHY, fromLabel=labels.get(c), label=labels.get(p))
        for c_kind, c, p_kind, p in edges
    ]


async def person_rows(
    graph: IGraphDBProvider, context: EntityAccessContext, org_id: str, ident: str, limit: int,
) -> tuple[list[dict], bool]:
    """The records the caller can read that link to this user, and whether there are more."""
    page = await list_accessible_person_records(
        graph, context, nodes=[(CollectionNames.USERS.value, ident)], edge_types=_PEOPLE,
        limit=max(1, min(limit, _LIST_CAP)),
    )
    ids = [str(r["_key"]) for r in page.records if r.get("_key")]
    rows = [r for r in await people_rows(graph, org_id, ids) if r["toId"] == ident]
    return rows, page.next_offset is not None or page.capped


async def grantees(graph: IGraphDBProvider, user_key: str, org_id: str) -> set[str]:
    """The ids the caller reads as: itself, its teams, groups and roles, and its organisation (as the access check)."""
    access = await graph.get_knowledge_hub_access_v3(user_key, org_id)
    return _ids(access, "grantee_ids")


def _ids(access: dict[str, Any] | None, key: str) -> set[str]:
    return {str(i) for i in (access or {}).get(key) or []}


async def memberships(
    graph: IGraphDBProvider, user_key: str, org_id: str, team_ids: set[str],
) -> dict[tuple[str, str], str]:
    """The caller's own groups and roles as ``(kind, id) -> name``. No other member is read.

    All of them: visibility is decided from this, so a cap would hide the caller's own memberships. Except those of a
    connector whose access limit keeps the caller out (no licence allows permission sync), or of a custom source the
    caller cannot enter (its door needs no limit): they give access to nothing. ``gated_app_ids`` has weighed both.
    """
    access = await graph.get_knowledge_hub_access_v3(user_key, org_id)
    others = sorted(_ids(access, "grantee_ids") - {user_key, org_id} - team_ids)
    if not others:
        return {}
    found: dict[tuple[str, str], str] = {}
    connector_of: dict[tuple[str, str], str] = {}
    for kind, coll in (("group", CollectionNames.GROUPS.value), ("role", CollectionNames.ROLES.value)):
        docs = await graph.get_nodes_by_field_in(
            coll, "_key", others, return_fields=["_key", "name", "connectorId"], raise_on_error=True,
        )
        for doc in docs:
            ident = str(doc.get("_key") or doc.get("id"))
            found[(kind, ident)] = str(doc.get("name") or ident)
            connector_of[(kind, ident)] = str(doc.get("connectorId") or "")
    shut = sorted(set(connector_of.values()) - _ids(access, "gated_app_ids") - {""})
    if shut:
        apps = await graph.get_nodes_by_field_in(
            CollectionNames.APPS.value, "_key", shut, return_fields=["_key", "type", "accessLimit"], raise_on_error=True,
        )
        closed = {
            str(app.get("_key") or app.get("id")) for app in apps
            if app.get("accessLimit") is not None or is_custom_source(app.get("type"))
        }
        found = {key: name for key, name in found.items() if connector_of[key] not in closed}
    return found


async def grant_chain(
    graph: IGraphDBProvider, node_kind: str, ident: str, own: set[str],
) -> tuple[str, str, str] | None:
    """The caller's grant behind a node: ``(grantee kind, grantee id, node the grant sits on)``.

    The node itself first, then what it inherits permissions from. Only an edge held by one of ``own`` is
    returned; the other holders on the node are read and dropped.
    """
    coll = _NODE_COLLECTION.get(node_kind)
    if coll is None:
        return None
    kinds = {c: k for k, c in _NODE_COLLECTION.items()}
    order = list(_GRANTEE_KIND)
    frontier, seen = [(coll, ident)], {(coll, ident)}
    for _ in range(_INHERIT_HOPS):
        parents: list[tuple[str, str]] = []
        for holder_coll, holder in frontier:
            ref = f"{holder_coll}/{holder}"
            edges = await graph.get_edges_to_node(ref, CollectionNames.PERMISSION.value, raise_on_error=True)
            holders = [_end(e, "from") for e in edges or []]
            mine = sorted((h for h in holders if h[0] in _GRANTEE_KIND and h[1] in own), key=lambda h: order.index(h[0]))
            if mine:
                return _GRANTEE_KIND[mine[0][0]], mine[0][1], f"{kinds.get(holder_coll, 'record')}:{holder}"
            if holder_coll == CollectionNames.APPS.value:
                continue
            up = await graph.get_edges_from_node(ref, CollectionNames.INHERIT_PERMISSIONS.value, raise_on_error=True)
            for edge in up or []:
                parent = _end(edge, "to")
                if parent[1] and parent not in seen:
                    seen.add(parent)
                    parents.append(parent)
        if not parents:
            break
        frontier = parents
    return None
