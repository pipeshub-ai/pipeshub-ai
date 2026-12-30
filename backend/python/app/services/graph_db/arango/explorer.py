"""The data explorer's reads (``IGraphDBProvider.explorer_*``) on ArangoDB.

ArangoDB does not scope by the bound org, so every read filters on ``orgId``: a node is in the org when its ``orgId`` is the org's, and a neighbour
without an ``orgId`` is shown only through an anchor that is. Collection names are bound as ``@@collection`` and checked against the store's own
list first, so a caller cannot name a system collection.
"""
from __future__ import annotations

from typing import Any

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import EDGE_COLLECTION_TO_RELATIONSHIP
from app.services.graph_db.memory_collections import is_memory_collection

_EDGE_COLLECTIONS = frozenset(EDGE_COLLECTION_TO_RELATIONSHIP) | {CollectionNames.RECORD_LINKS.value}
_IN_ORG = "({v} == null OR {v}.orgId == null OR {v}.orgId == @org)"


class ArangoExplorerMixin:
    http_client: Any

    async def _explorer_collections(self) -> tuple[list[str], list[str]]:
        names = await self.http_client.execute_aql(
            "FOR c IN COLLECTIONS() FILTER NOT STARTS_WITH(c.name, '_') RETURN c.name") or []
        names = [n for n in names if not is_memory_collection(n)]      # memory's own items are no explorer data (T-10)
        return sorted(n for n in names if n not in _EDGE_COLLECTIONS), sorted(n for n in names if n in _EDGE_COLLECTIONS)

    async def _explorer_check(self, collection: str, *, edge: bool) -> None:
        nodes, edges = await self._explorer_collections()
        if collection not in (edges if edge else nodes):
            raise ValueError(f"unknown collection {collection!r}")

    async def explorer_collection_counts(self, org_id: str, *, cap: int) -> dict[str, dict[str, int]]:
        node_colls, edge_colls = await self._explorer_collections()
        nodes, edges = {}, {}
        for coll in node_colls:
            rows = await self.http_client.execute_aql(
                "FOR d IN @@c FILTER d.orgId == @org LIMIT @cap COLLECT WITH COUNT INTO n RETURN n",
                bind_vars={"@c": coll, "org": org_id, "cap": cap})
            if rows and rows[0]:
                nodes[coll] = rows[0]
        for coll in edge_colls:
            rows = await self.http_client.execute_aql(
                "FOR e IN @@c FILTER DOCUMENT(e._from).orgId == @org LIMIT @cap COLLECT WITH COUNT INTO n RETURN n",
                bind_vars={"@c": coll, "org": org_id, "cap": cap})
            if rows and rows[0]:
                edges[coll] = rows[0]
        return {"nodes": nodes, "edges": edges}

    async def explorer_find_nodes(self, org_id: str, collection: str, *, field: str | None = None, op: str = "eq",
                                  value: str | None = None, limit: int = 50, after: str | None = None) -> list[dict]:
        await self._explorer_check(collection, edge=False)
        cond = "true"
        if field is not None:
            text = "d._key" if field == "id" else "TO_STRING(d[@field])"
            try:
                cond = {"eq": f"{text} == @value", "prefix": f"STARTS_WITH({text}, @value)",
                        "contains": f"CONTAINS(LOWER({text}), LOWER(@value))"}[op]
            except KeyError:
                raise ValueError(f"unknown op {op!r}") from None
        bind: dict[str, Any] = {"@c": collection, "org": org_id, "after": after, "limit": limit}
        if field is not None:
            bind["value"] = value or ""
            if field != "id":
                bind["field"] = field
        rows = await self.http_client.execute_aql(
            f"""FOR d IN @@c FILTER d.orgId == @org AND (@after == null OR d._key > @after) AND {cond}
            SORT d._key LIMIT @limit RETURN MERGE(UNSET(d, '_id', '_rev'), {{id: d._key}})""", bind_vars=bind)
        return list(rows or [])

    async def explorer_edge_counts(self, org_id: str, collection: str, node_id: str, *, cap: int) -> list[dict[str, Any]]:
        await self._explorer_check(collection, edge=False)
        _, edge_colls = await self._explorer_collections()
        anchor = f"{collection}/{node_id}"
        found = await self.http_client.execute_aql(
            "FOR d IN @@c FILTER d._key == @id AND d.orgId == @org LIMIT 1 RETURN 1",
            bind_vars={"@c": collection, "id": node_id, "org": org_id})
        if not found:
            return []
        out: list[dict[str, Any]] = []
        for coll in edge_colls:
            for direction, near, far in (("out", "_from", "_to"), ("in", "_to", "_from")):
                rows = await self.http_client.execute_aql(
                    f"""FOR e IN @@c FILTER e.{near} == @anchor LET m = DOCUMENT(e.{far}) FILTER {_IN_ORG.format(v="m")}
                    LIMIT @cap COLLECT WITH COUNT INTO n RETURN n""",
                    bind_vars={"@c": coll, "anchor": anchor, "org": org_id, "cap": cap})
                if rows and rows[0]:
                    out.append({"edgeCollection": coll, "direction": direction, "count": rows[0]})
        return out

    async def explorer_neighbours(self, org_id: str, collection: str, node_id: str, *, edge_collection: str, direction: str,
                                  limit: int = 100, after: list[str] | None = None) -> list[dict[str, Any]]:
        if direction not in ("out", "in"):
            raise ValueError(f"unknown direction {direction!r}")
        await self._explorer_check(collection, edge=False)
        await self._explorer_check(edge_collection, edge=True)
        near, far = ("_from", "_to") if direction == "out" else ("_to", "_from")
        a_far, a_key = [*after, "", ""][:2] if after else (None, None)
        rows = await self.http_client.execute_aql(
            f"""FOR a IN @@c FILTER a._key == @id AND a.orgId == @org LIMIT 1
            FOR e IN @@ec FILTER e.{near} == a._id
              FILTER @a_far == null OR e.{far} > @a_far OR (e.{far} == @a_far AND e._key > @a_key)
              LET m = DOCUMENT(e.{far}) FILTER {_IN_ORG.format(v="m")}
              SORT e.{far}, e._key LIMIT @limit
              RETURN {{edge: UNSET(e, '_id', '_rev'), doc: m == null ? null : UNSET(m, '_id', '_rev')}}""",
            bind_vars={"@c": collection, "@ec": edge_collection, "id": node_id, "org": org_id,
                       "a_far": a_far, "a_key": a_key, "limit": limit})
        items = []
        for r in rows or []:
            e = r["edge"]
            far_coll, far_id = e[far].split("/", 1)
            props = {k: v for k, v in e.items() if k not in ("_from", "_to", "_key")}
            doc = None if r["doc"] is None else {**{k: v for k, v in r["doc"].items() if k != "_key"}, "id": far_id}
            items.append({
                "edge": {"collection": edge_collection, "from": e["_from"], "to": e["_to"], "key": e["_key"], "props": props},
                "node": {"collection": far_coll, "id": far_id, "doc": doc},
                "cursor": [e[far], e["_key"]],
            })
        return items
