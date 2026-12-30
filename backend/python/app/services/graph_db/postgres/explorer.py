"""The data explorer's reads (``IGraphDBProvider.explorer_*``): bounded reads of ``graph.nodes`` and ``graph.edges`` in the bound org.

Collections are found with a skip scan of the primary keys (``org_id, coll, ...``), so listing them costs one index probe per collection, and each
count reads at most ``cap`` index entries. Every read is indexed: nodes by their key, out-edges by the edges' key (``org_id, coll, from_id``), in-edges
by ``edges_by_target`` (``org_id, coll, to_id``). Every statement is a literal: one per shape of the request, never formatted.
"""
from __future__ import annotations

from typing import Any

from app.services.graph_db.memory_collections import is_memory_collection
from app.services.graph_db.postgres.base import PgBase, _doc

_NODE_COUNTS = """/* pipeshub:graph.explorer_node_counts */ WITH RECURSIVE c AS (
    (SELECT n.coll FROM graph.nodes n WHERE n.org_id = $1 ORDER BY n.coll LIMIT 1)
    UNION ALL
    SELECT (SELECT x.coll FROM graph.nodes x WHERE x.org_id = $1 AND x.coll > c.coll ORDER BY x.coll LIMIT 1) FROM c WHERE c.coll IS NOT NULL)
SELECT c.coll, (SELECT count(*) FROM (SELECT 1 FROM graph.nodes y WHERE y.org_id = $1 AND y.coll = c.coll LIMIT $2) z) AS n
FROM c WHERE c.coll IS NOT NULL"""

_EDGE_COUNTS = """/* pipeshub:graph.explorer_edge_counts */ WITH RECURSIVE c AS (
    (SELECT e.coll FROM graph.edges e WHERE e.org_id = $1 ORDER BY e.coll LIMIT 1)
    UNION ALL
    SELECT (SELECT x.coll FROM graph.edges x WHERE x.org_id = $1 AND x.coll > c.coll ORDER BY x.coll LIMIT 1) FROM c WHERE c.coll IS NOT NULL)
SELECT c.coll, (SELECT count(*) FROM (SELECT 1 FROM graph.edges y WHERE y.org_id = $1 AND y.coll = c.coll LIMIT $2) z) AS n
FROM c WHERE c.coll IS NOT NULL"""

# The value is $5 and, for a document field, the field name is $6: bound, never pasted.
_FIND_ALL = """/* pipeshub:graph.explorer_find_nodes */ SELECT n.id, n.doc
    FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2 AND ($3::text IS NULL OR n.id > $3)
    ORDER BY n.id LIMIT $4"""
_FIND_ID_EQ = """/* pipeshub:graph.explorer_find_nodes */ SELECT n.id, n.doc
    FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2 AND ($3::text IS NULL OR n.id > $3)
      AND n.id = $5::text
    ORDER BY n.id LIMIT $4"""
_FIND_ID_PREFIX = """/* pipeshub:graph.explorer_find_nodes */ SELECT n.id, n.doc
    FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2 AND ($3::text IS NULL OR n.id > $3)
      AND n.id LIKE $5::text || '%'
    ORDER BY n.id LIMIT $4"""
_FIND_ID_CONTAINS = """/* pipeshub:graph.explorer_find_nodes */ SELECT n.id, n.doc
    FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2 AND ($3::text IS NULL OR n.id > $3)
      AND n.id ILIKE '%' || $5::text || '%'
    ORDER BY n.id LIMIT $4"""
_FIND_DOC_EQ = """/* pipeshub:graph.explorer_find_nodes */ SELECT n.id, n.doc
    FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2 AND ($3::text IS NULL OR n.id > $3)
      AND (n.doc ->> $6::text) = $5::text
    ORDER BY n.id LIMIT $4"""
_FIND_DOC_PREFIX = """/* pipeshub:graph.explorer_find_nodes */ SELECT n.id, n.doc
    FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2 AND ($3::text IS NULL OR n.id > $3)
      AND (n.doc ->> $6::text) LIKE $5::text || '%'
    ORDER BY n.id LIMIT $4"""
_FIND_DOC_CONTAINS = """/* pipeshub:graph.explorer_find_nodes */ SELECT n.id, n.doc
    FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2 AND ($3::text IS NULL OR n.id > $3)
      AND (n.doc ->> $6::text) ILIKE '%' || $5::text || '%'
    ORDER BY n.id LIMIT $4"""

_NODE_EDGE_COUNTS = """/* pipeshub:graph.explorer_node_edge_counts */ WITH RECURSIVE c AS (
    (SELECT e.coll FROM graph.edges e WHERE e.org_id = $1 ORDER BY e.coll LIMIT 1)
    UNION ALL
    SELECT (SELECT x.coll FROM graph.edges x WHERE x.org_id = $1 AND x.coll > c.coll ORDER BY x.coll LIMIT 1) FROM c WHERE c.coll IS NOT NULL)
SELECT c.coll,
    (SELECT count(*) FROM (SELECT 1 FROM graph.edges o WHERE o.org_id = $1 AND o.coll = c.coll AND o.from_id = $3 AND o.from_coll = $2 LIMIT $4) a) AS out_n,
    (SELECT count(*) FROM (SELECT 1 FROM graph.edges i WHERE i.org_id = $1 AND i.coll = c.coll AND i.to_id = $3 AND i.to_coll = $2 LIMIT $4) b) AS in_n
FROM c WHERE c.coll IS NOT NULL"""

_NEIGHBOURS_OUT = """/* pipeshub:graph.explorer_neighbours_out */ SELECT e.from_coll, e.from_id, e.to_coll AS far_coll, e.to_id AS far_id, e.ekey,
        e.doc AS edoc, n.doc AS ndoc
    FROM graph.edges e LEFT JOIN graph.nodes n ON n.org_id = e.org_id AND n.coll = e.to_coll AND n.id = e.to_id
    WHERE e.org_id = $1 AND e.coll = $2 AND e.from_id = $3 AND e.from_coll = $4
      AND ($5::text IS NULL OR (e.to_id, e.to_coll, e.ekey) > ($5, $6, $7))
    ORDER BY e.to_id, e.to_coll, e.ekey LIMIT $8"""
_NEIGHBOURS_IN = """/* pipeshub:graph.explorer_neighbours_in */ SELECT e.to_coll, e.to_id, e.from_coll AS far_coll, e.from_id AS far_id, e.ekey,
        e.doc AS edoc, n.doc AS ndoc
    FROM graph.edges e LEFT JOIN graph.nodes n ON n.org_id = e.org_id AND n.coll = e.from_coll AND n.id = e.from_id
    WHERE e.org_id = $1 AND e.coll = $2 AND e.to_id = $3 AND e.to_coll = $4
      AND ($5::text IS NULL OR (e.from_id, e.from_coll, e.ekey) > ($5, $6, $7))
    ORDER BY e.from_id, e.from_coll, e.ekey LIMIT $8"""


def _like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _refuse_memory(collection: str) -> None:
    # Memory's own items are not graph data an explorer shows (memory_collections.py, T-10).
    if is_memory_collection(collection):
        raise ValueError(f"unknown collection {collection!r}")


class ExplorerMixin(PgBase):
    async def explorer_collection_counts(self, org_id: str, *, cap: int) -> dict[str, dict[str, int]]:
        async def read(tx: Any) -> dict[str, dict[str, int]]:  # noqa: ANN401
            nodes = await tx.fetch(_NODE_COUNTS, org_id, cap)
            edges = await tx.fetch(_EDGE_COUNTS, org_id, cap)
            return {"nodes": {r["coll"]: r["n"] for r in nodes if not is_memory_collection(r["coll"])},
                    "edges": {r["coll"]: r["n"] for r in edges}}
        return await self._q(read, None)

    async def explorer_find_nodes(self, org_id: str, collection: str, *, field: str | None = None, op: str = "eq",
                                  value: str | None = None, limit: int = 50, after: str | None = None) -> list[dict]:
        _refuse_memory(collection)
        args: list[Any] = [org_id, collection, after, limit]
        if op not in ("eq", "prefix", "contains"):
            raise ValueError(f"unknown op {op!r}")
        sql = _FIND_ALL
        if field is not None:
            args.append(value if op == "eq" else _like(value or ""))
            if field == "id":
                sql = _FIND_ID_EQ if op == "eq" else _FIND_ID_PREFIX if op == "prefix" else _FIND_ID_CONTAINS
            else:
                args.append(field)
                sql = _FIND_DOC_EQ if op == "eq" else _FIND_DOC_PREFIX if op == "prefix" else _FIND_DOC_CONTAINS
        rows = await self._q(lambda tx: tx.fetch(sql, *args), None)
        return [{**_doc(r["doc"]), "id": r["id"]} for r in rows]

    async def explorer_edge_counts(self, org_id: str, collection: str, node_id: str, *, cap: int) -> list[dict[str, Any]]:
        _refuse_memory(collection)
        rows = await self._q(lambda tx: tx.fetch(_NODE_EDGE_COUNTS, org_id, collection, node_id, cap), None)
        out: list[dict[str, Any]] = []
        for r in rows:
            out += [{"edgeCollection": r["coll"], "direction": d, "count": r[k]} for d, k in (("out", "out_n"), ("in", "in_n")) if r[k]]
        return out

    async def explorer_neighbours(self, org_id: str, collection: str, node_id: str, *, edge_collection: str, direction: str,
                                  limit: int = 100, after: list[str] | None = None) -> list[dict[str, Any]]:
        _refuse_memory(collection)
        if direction not in ("out", "in"):
            raise ValueError(f"unknown direction {direction!r}")
        sql = _NEIGHBOURS_OUT if direction == "out" else _NEIGHBOURS_IN
        a_id, a_coll, a_key = [*after, None, None, None][:3] if after else (None, None, None)
        rows = await self._q(lambda tx: tx.fetch(sql, org_id, edge_collection, node_id, collection, a_id, a_coll, a_key, limit), None)
        near = f"{collection}/{node_id}"
        items = []
        for r in rows:
            far = f"{r['far_coll']}/{r['far_id']}"
            items.append({
                "edge": {"collection": edge_collection, "from": near if direction == "out" else far, "to": far if direction == "out" else near,
                         "key": r["ekey"], "props": _doc(r["edoc"])},
                "node": {"collection": r["far_coll"], "id": r["far_id"], "doc": None if r["ndoc"] is None else _doc(r["ndoc"])},
                "cursor": [r["far_id"], r["far_coll"], r["ekey"]],
            })
        return items
