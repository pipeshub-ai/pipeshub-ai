"""The data explorer's reads (``IGraphDBProvider.explorer_*``) on Neo4j.

Neo4j does not scope by the bound org, so every read filters on ``orgId``: a node is in the org when its ``orgId`` is the org's, and a neighbour
without an ``orgId`` is shown only through an anchor that is. Labels and relationship types come from the fixed maps in
``app.config.constants.neo4j`` and are pasted into the query only from those maps, never from the caller.
"""
from __future__ import annotations

from typing import Any

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import (
    COLLECTION_TO_LABEL,
    EDGE_COLLECTION_TO_RELATIONSHIP,
    Neo4jRelationshipType,
)

_LABEL_TO_COLLECTION = {label: coll for coll, label in COLLECTION_TO_LABEL.items()}
_EDGE_TO_REL = {**EDGE_COLLECTION_TO_RELATIONSHIP, CollectionNames.RECORD_LINKS.value: Neo4jRelationshipType.RECORD_LINK.value}
_REL_TO_EDGE = {rel: coll for coll, rel in _EDGE_TO_REL.items()}
_IN_ORG = "coalesce({v}.orgId, $org) = $org"


def _label(collection: str) -> str:
    try:
        return COLLECTION_TO_LABEL[collection]
    except KeyError:
        raise ValueError(f"unknown collection {collection!r}") from None


def _rel(edge_collection: str) -> str:
    try:
        return _EDGE_TO_REL[edge_collection]
    except KeyError:
        raise ValueError(f"unknown edge collection {edge_collection!r}") from None


def _collection_of(labels: list[str]) -> str:
    return next((_LABEL_TO_COLLECTION[x] for x in labels if x in _LABEL_TO_COLLECTION), labels[0] if labels else "")


class Neo4jExplorerMixin:
    client: Any

    async def explorer_collection_counts(self, org_id: str, *, cap: int) -> dict[str, dict[str, int]]:
        nodes, edges = {}, {}
        for coll, label in COLLECTION_TO_LABEL.items():
            rows = await self.client.execute_query(
                f"CALL {{ MATCH (n:`{label}`) WHERE n.orgId = $org RETURN n LIMIT $cap }} RETURN count(n) AS c",
                parameters={"org": org_id, "cap": cap})
            if rows and rows[0]["c"]:
                nodes[coll] = rows[0]["c"]
        for coll, rel in _EDGE_TO_REL.items():
            rows = await self.client.execute_query(
                f"CALL {{ MATCH (a)-[r:`{rel}`]->() WHERE a.orgId = $org RETURN r LIMIT $cap }} RETURN count(r) AS c",
                parameters={"org": org_id, "cap": cap})
            if rows and rows[0]["c"]:
                edges[coll] = rows[0]["c"]
        return {"nodes": nodes, "edges": edges}

    async def explorer_find_nodes(self, org_id: str, collection: str, *, field: str | None = None, op: str = "eq",
                                  value: str | None = None, limit: int = 50, after: str | None = None) -> list[dict]:
        cond = "true"
        if field is not None:
            text = "n.id" if field == "id" else "toString(n[$field])"
            try:
                cond = {"eq": f"{text} = $value", "prefix": f"{text} STARTS WITH $value",
                        "contains": f"toLower({text}) CONTAINS toLower($value)"}[op]
            except KeyError:
                raise ValueError(f"unknown op {op!r}") from None
        rows = await self.client.execute_query(
            f"""MATCH (n:`{_label(collection)}`) WHERE n.orgId = $org AND ($after IS NULL OR n.id > $after) AND {cond}
            RETURN properties(n) AS n ORDER BY n.id LIMIT $limit""",
            parameters={"org": org_id, "after": after, "limit": limit, "field": field, "value": value or ""})
        return [dict(r["n"]) for r in rows or []]

    async def explorer_edge_counts(self, org_id: str, collection: str, node_id: str, *, cap: int) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for direction, pattern in (("out", "(n)-[r]->(m)"), ("in", "(n)<-[r]-(m)")):
            rows = await self.client.execute_query(
                f"""MATCH (n:`{_label(collection)}` {{id: $id}}) WHERE n.orgId = $org
                MATCH {pattern} WHERE {_IN_ORG.format(v="m")}
                RETURN type(r) AS t, count(r) AS c""",
                parameters={"org": org_id, "id": node_id})
            out += [{"edgeCollection": _REL_TO_EDGE.get(r["t"], r["t"]), "direction": direction, "count": min(r["c"], cap)}
                    for r in rows or [] if r["c"]]
        return out

    async def explorer_neighbours(self, org_id: str, collection: str, node_id: str, *, edge_collection: str, direction: str,
                                  limit: int = 100, after: list[str] | None = None) -> list[dict[str, Any]]:
        if direction not in ("out", "in"):
            raise ValueError(f"unknown direction {direction!r}")
        rel = _rel(edge_collection)
        pattern = f"(n)-[r:`{rel}`]->(m)" if direction == "out" else f"(n)<-[r:`{rel}`]-(m)"
        a_id, a_key = [*after, "", ""][:2] if after else (None, None)
        rows = await self.client.execute_query(
            f"""MATCH (n:`{_label(collection)}` {{id: $id}}) WHERE n.orgId = $org
            MATCH {pattern} WHERE {_IN_ORG.format(v="m")}
            WITH r, m, coalesce(m.id, elementId(m)) AS mid, elementId(r) AS rk
            WHERE $a_id IS NULL OR mid > $a_id OR (mid = $a_id AND rk > $a_key)
            RETURN properties(r) AS props, properties(m) AS doc, labels(m) AS labels, mid, rk
            ORDER BY mid, rk LIMIT $limit""",
            parameters={"org": org_id, "id": node_id, "a_id": a_id, "a_key": a_key, "limit": limit})
        items = []
        for r in rows or []:
            far = f"{_collection_of(r['labels'])}/{r['mid']}"
            near = f"{collection}/{node_id}"
            items.append({
                "edge": {"collection": edge_collection, "from": near if direction == "out" else far,
                         "to": far if direction == "out" else near, "key": r["rk"], "props": dict(r["props"] or {})},
                "node": {"collection": _collection_of(r["labels"]), "id": r["mid"], "doc": dict(r["doc"] or {})},
                "cursor": [r["mid"], r["rk"]],
            })
        return items
