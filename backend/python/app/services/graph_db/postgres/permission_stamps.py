"""`StampGraph` over PostgreSQL. Same definitions as the Neo4j view (see `neo4j/permission_stamps.py`), and a node deleted at its source counts as deleted, as
the access check (``access.py``) reads it.

Every read is by key: the statements run under ``kg.reader.seeks`` and ask for their index's order, so their plans do not depend on table statistics."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, TypeVar

from app.core.org_context import instrument_org_methods
from app.services.graph_db.neo4j.permission_stamps import to_node
from app.services.graph_db.postgres.kg.reader import records_after, seeks
from app.services.permissions.errors import ViewerScopesUnavailable
from app.services.permissions.ports import SUBTREE_DEPTH, StampApp, StampNode

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from app.core.db import Tx

T = TypeVar("T")

APP = """/* pipeshub:graph.stamp_app */ SELECT coalesce(a.doc->>'type', '') AS type, (coalesce(a.doc->>'permissionModel', '') = 'APP_LEVEL' AND coalesce(a.doc->>'accessLimit', '') <> 'CREATOR') OR coalesce(a.doc->>'type' = 'KB', false) AS opens
    FROM graph.nodes a WHERE a.org_id = $1 AND a.coll = 'apps' AND a.id = $2 AND a.doc->>'orgId' = $1"""
# The vetted read of graph_0009 (a deleted group counts here too), and the statement for a connector id out of its bounds.
DECLARED = "/* pipeshub:graph.stamp_declared */ SELECT EXISTS (SELECT 1 FROM graph.declared_record_groups($1))"
DECLARED_LONG = """/* pipeshub:graph.stamp_declared_long */ SELECT EXISTS (SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'recordGroups'
    AND doc->>'connectorId' = $2 AND doc->>'permissionModel' = 'RECORD_GROUP_LEVEL')"""

NODES = """/* pipeshub:graph.stamp_nodes */ SELECT n.id, CASE n.coll WHEN 'records' THEN 'record' WHEN 'recordGroups' THEN 'group' ELSE 'app' END AS kind,
    coalesce(n.doc->>'connectorId', n.id) AS connector, n.doc->>'accessRule' AS rule, n.doc->>'permissionModel' AS model, n.doc->>'virtualRecordId' AS vrid,
    coalesce((n.doc->>'isDeleted')::boolean, false) OR coalesce((n.doc->>'isDeletedAtSource')::boolean, false) AS deleted,
    coalesce((n.doc->>'isPlaceholder')::boolean, false) AS placeholder,
    ARRAY(SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.to_id >= n.id AND e.to_id <= n.id AND e.to_coll = n.coll
      AND e.from_coll IN ('records', 'recordGroups', 'apps') AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') ORDER BY e.to_id) AS parents,
    ARRAY(SELECT e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'inheritPermissions' AND e.from_id >= n.id AND e.from_id <= n.id AND e.from_coll = n.coll
      ORDER BY e.from_id) AS inherits,
    (SELECT true FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'permission' AND e.to_id >= n.id AND e.to_id <= n.id AND e.to_coll = n.coll
      ORDER BY e.to_id LIMIT 1) IS NOT NULL AS granted,
    ARRAY(SELECT e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.from_id >= n.id AND e.from_id <= n.id AND e.from_coll = n.coll
      AND e.to_coll = 'recordGroups' ORDER BY e.from_id) AS groups,
    (SELECT true FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.from_id >= n.id AND e.from_id <= n.id AND e.from_coll = n.coll
      AND e.to_coll = 'apps' AND e.to_id = n.doc->>'connectorId' ORDER BY e.from_id LIMIT 1) IS NOT NULL AS "belongsApp"
    FROM unnest($2::text[]) AS k(i) CROSS JOIN unnest(ARRAY['records', 'recordGroups', 'apps']) AS c(coll)
    CROSS JOIN LATERAL (SELECT x.coll, x.id, x.doc FROM graph.nodes x WHERE x.org_id = $1 AND x.coll = c.coll AND x.id = k.i OFFSET 0) n WHERE n.doc->>'orgId' = $1"""

START = """/* pipeshub:graph.stamp_subtree_start */ SELECT n.coll, n.id, n.doc->>'virtualRecordId' AS vrid
    FROM unnest($2::text[]) AS k(i) CROSS JOIN unnest(ARRAY['records', 'recordGroups']) AS c(coll)
    CROSS JOIN LATERAL (SELECT x.coll, x.id, x.doc FROM graph.nodes x WHERE x.org_id = $1 AND x.coll = c.coll AND x.id = k.i OFFSET 0) n WHERE n.doc->>'orgId' = $1"""
# One level of the subtree, over hierarchy edges alone; the caller keeps the visited set (as the Neo4j view).
LEVEL = """/* pipeshub:graph.stamp_subtree_level */ SELECT n.coll, n.id, n.doc->>'virtualRecordId' AS vrid
    FROM unnest($2::text[], $3::text[]) AS k(c, i)
    CROSS JOIN LATERAL (SELECT e.to_coll, e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.from_id >= k.i AND e.from_id <= k.i
      AND e.from_coll = k.c AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') ORDER BY e.from_id OFFSET 0) e
    CROSS JOIN LATERAL (SELECT x.coll, x.id, x.doc FROM graph.nodes x WHERE x.org_id = $1 AND x.coll = e.to_coll AND x.id = e.to_id OFFSET 0) n WHERE n.doc->>'orgId' = $1"""


class PostgresStampGraph:
    def __init__(self, run: Callable[[Callable[[Tx], Awaitable[Any]]], Awaitable[Any]]) -> None:
        """``run`` reads in a unit of its own (``PgBase._q``)."""
        self._run = run

    async def _read(self, fn: Callable[[Tx], Awaitable[T]]) -> T:
        try:
            return await self._run(fn)
        except ViewerScopesUnavailable:
            raise
        except Exception as exc:
            raise ViewerScopesUnavailable("graph_error") from exc

    async def app(self, org_id: str, app_id: str) -> StampApp:
        async def go(tx: Tx) -> StampApp:
            row = await tx.fetchrow(APP, org_id, app_id)
            declared = await (tx.fetchval(DECLARED, app_id) if 0 < len(app_id) <= 200 else tx.fetchval(DECLARED_LONG, org_id, app_id))
            return StampApp(row["type"] if row else "", bool(row and row["opens"]), bool(declared))
        return await self._read(go)

    async def nodes(self, org_id: str, ids: frozenset[str]) -> dict[str, StampNode]:
        async def go(tx: Tx) -> dict[str, StampNode]:
            async with seeks(tx):
                rows = await tx.fetch(NODES, org_id, sorted(ids))
            return {n.id: n for n in (to_node(dict(r)) for r in rows)}
        return await self._read(go) if ids else {}

    async def record_page(self, org_id: str, app_id: str, after: str | None, limit: int) -> list[str]:
        return await self._read(lambda tx: records_after(tx, org_id, app_id, after or "", limit))

    async def subtree_vrids(self, org_id: str, ids: Sequence[str]) -> list[str]:
        async def go(tx: Tx) -> list[str]:
            seen: set[tuple[str, str]] = set()
            vrids: set[str] = set()
            async with seeks(tx):
                rows = await tx.fetch(START, org_id, sorted(set(ids)))
                for depth in range(SUBTREE_DEPTH + 2):
                    frontier = sorted({(r["coll"], r["id"]) for r in rows} - seen)
                    if not frontier:
                        break
                    if depth > SUBTREE_DEPTH:
                        raise ViewerScopesUnavailable("subtree_too_deep")
                    seen.update(frontier)
                    vrids.update(r["vrid"] for r in rows if r["coll"] == "records" and r["vrid"])
                    rows = await tx.fetch(LEVEL, org_id, [c for c, _ in frontier], [i for _, i in frontier])
            return sorted(vrids)
        return await self._read(go) if ids else []


instrument_org_methods(PostgresStampGraph)
