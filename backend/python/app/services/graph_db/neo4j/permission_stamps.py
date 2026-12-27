"""`StampGraph` over Neo4j: what a stamper (`app.services.permissions.projector`) reads about records and record groups.

Same definitions as `permission_scopes.py` (hierarchy = PARENT_CHILD and ATTACHMENT node relations; inherits =
INHERIT_PERMISSIONS; granted = a PERMISSION edge into the node). A failed read raises `ViewerScopesUnavailable`, never an
empty answer: an empty answer would stamp a record Container.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.org_context import instrument_org_methods
from app.services.graph_db.common.app_opens import cypher_app_opens
from app.services.graph_db.neo4j.kh_scope import by_ids
from app.services.permissions.errors import ViewerScopesUnavailable
from app.services.permissions.ports import (
    CLOSURE_DEPTH,
    SUBTREE_DEPTH,
    StampApp,
    StampNode,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from app.services.graph_db.neo4j.neo4j_client import Neo4jClient

_HIER = "['PARENT_CHILD', 'ATTACHMENT']"

APP = """
OPTIONAL MATCH (a:App {id: $app}) WHERE a.orgId = $org
RETURN a IS NOT NULL AND __APP_OPENS__ AS opens, coalesce(a.type, '') AS type,
       EXISTS { MATCH (g:RecordGroup) WHERE g.connectorId = $app AND g.orgId = $org AND g.permissionModel = 'RECORD_GROUP_LEVEL' } AS groupLevel
""".replace("__APP_OPENS__", cypher_app_opens("a"))

_ROW = f"""
RETURN n.id AS id, CASE WHEN n:Record THEN 'record' WHEN n:RecordGroup THEN 'group' ELSE 'app' END AS kind,
       coalesce(n.connectorId, n.id) AS connector, n.accessRule AS rule, coalesce(n.isDeleted, false) AS deleted,
       coalesce(n.isPlaceholder, false) AS placeholder, n.permissionModel AS model, n.virtualRecordId AS vrid,
       [(p)-[h:NODE_RELATION]->(n) WHERE h.relationshipType IN {_HIER} | p.id] AS parents,
       [(n)-[:INHERIT_PERMISSIONS]->(q) | q.id] AS inherits,
       EXISTS {{ ()-[:PERMISSION]->(n) }} AS granted,
       [(n)-[:BELONGS_TO]->(g:RecordGroup) | g.id] AS groups,
       EXISTS {{ (n)-[:BELONGS_TO]->(a:App) WHERE a.id = n.connectorId }} AS belongsApp"""

NODES = f"""
{by_ids("n", "Record|RecordGroup|App", "$ids")}
WITH n WHERE n.orgId = $org
{_ROW}
"""

# The closure of the ids in one statement (`StampGraph.closure_step`): their hierarchy ancestors, the record groups of those, the groups' chains,
# and the hierarchy ancestors of the groups. Each walk is a breadth-first `ANY SHORTEST` search bounded by `CLOSURE_DEPTH`, so a node reached by
# several routes (a second parent, a diamond) is visited once instead of once per path. Every node walked through is of this organisation.
# A record's row also carries its app's facts (as `APP` reads them for its connector), so a stamper needs no separate app read.
_UP = f"(()<-[h:NODE_RELATION WHERE h.relationshipType IN {_HIER}]-(p WHERE p.orgId = $org)){{0,{CLOSURE_DEPTH}}}"
_CHAIN = f"(()-[:BELONGS_TO]->(y:RecordGroup WHERE y.orgId = $org)){{0,{CLOSURE_DEPTH}}}"
STEP = f"""
{by_ids("s", "Record|RecordGroup|App", "$ids")}
WITH s WHERE s.orgId = $org
CALL (s) {{ MATCH ANY SHORTEST (s){_UP}(n) RETURN n }}
WITH collect(DISTINCT n) AS line
CALL (line) {{
  UNWIND line AS x
  OPTIONAL MATCH (x)-[:BELONGS_TO]->(g:RecordGroup) WHERE g.orgId = $org
  WITH line, collect(DISTINCT g) AS direct
  RETURN direct + [y IN line WHERE y:RecordGroup] AS tops
}}
CALL (tops) {{ UNWIND tops AS t MATCH ANY SHORTEST (t){_CHAIN}(c) RETURN collect(DISTINCT c) AS chain }}
CALL (chain) {{ UNWIND chain AS c MATCH ANY SHORTEST (c){_UP}(u) RETURN collect(DISTINCT u) AS above }}
UNWIND line + chain + above AS n
WITH DISTINCT n WHERE n.orgId = $org AND (n:Record OR n:RecordGroup OR n:App)
{_ROW},
       CASE WHEN n:Record AND n.connectorId IS NOT NULL THEN {{
         opens: EXISTS {{ MATCH (a:App {{id: n.connectorId}}) WHERE a.orgId = $org AND {cypher_app_opens('a')} }},
         type: coalesce(head(COLLECT {{ MATCH (a:App {{id: n.connectorId}}) WHERE a.orgId = $org RETURN a.type }}), ''),
         groupLevel: EXISTS {{ MATCH (g:RecordGroup) WHERE g.connectorId = n.connectorId AND g.orgId = $org AND g.permissionModel = 'RECORD_GROUP_LEVEL' }}
       }} END AS app
"""

# Paged by the (connectorId, id) index in its order (ensure_schema creates it), as the knowledge-hub scope read does: the cursor seeks, and
# nothing sorts the connector's records. The hint fails the read, never the answer, when the index is missing.
PAGE = """
MATCH (r:Record) USING INDEX r:Record(connectorId, id)
WHERE r.connectorId = $app AND r.id > $after AND r.orgId = $org
WITH r ORDER BY r.connectorId, r.id LIMIT $limit
RETURN r.id AS id
"""

# The subtree is walked one level at a time (one bounded query per level over the frontier, a visited set kept here): a single variable-length
# pattern enumerates PATHS, which grows as 2^depth on stacked diamonds or parallel edges. EVERY edge walked is a hierarchy edge (a record reached
# only through a link edge is not below it) and every node is of this organisation.
START = f"""
{by_ids("a", "Record|RecordGroup", "$ids")}
WITH a WHERE a.orgId = $org
RETURN a.id AS id, a:Record AS rec, a.virtualRecordId AS vrid
"""

LEVEL = f"""
MATCH (p)-[h:NODE_RELATION]->(c) WHERE p.id IN $frontier AND p.orgId = $org AND c.orgId = $org AND h.relationshipType IN {_HIER}
RETURN DISTINCT c.id AS id, c:Record AS rec, c.virtualRecordId AS vrid
"""


def _ids(value: object) -> tuple[str, ...]:
    return tuple(sorted({str(x) for x in value if x})) if isinstance(value, list) else ()


def to_node(r: dict[str, object]) -> StampNode:
    """One row of `NODES` (the same shape the ArangoDB query returns)."""
    return StampNode(
        id=str(r["id"]), kind=str(r["kind"]), connector_id=str(r["connector"] or ""), parents=_ids(r["parents"]),
        inherits=frozenset(_ids(r["inherits"])), rule=None if r["rule"] is None else str(r["rule"]), deleted=bool(r["deleted"]),
        placeholder=bool(r["placeholder"]), granted=bool(r["granted"]),
        group_level=r["kind"] == "group" and r["model"] == "RECORD_GROUP_LEVEL", groups=_ids(r["groups"]),
        vrid=None if r["vrid"] is None else str(r["vrid"]), belongs_app=bool(r.get("belongsApp")))


def step_apps(rows: Sequence[Mapping[str, object]]) -> dict[str, StampApp]:
    """The app facts a `closure_step` row of a record carries, by its connector (the same shape the ArangoDB query returns)."""
    out: dict[str, StampApp] = {}
    for r in rows:
        app = r.get("app")
        if isinstance(app, dict) and r.get("connector"):
            out[str(r["connector"])] = StampApp(str(app.get("type") or ""), bool(app.get("opens")), bool(app.get("groupLevel")))
    return out


class Neo4jStampGraph:
    def __init__(self, client: Callable[[], Neo4jClient | None]) -> None:
        self._get_client = client

    async def _rows(self, query: str, **params: object) -> list[dict[str, object]]:
        try:
            client = self._get_client()
            if client is None:
                raise ConnectionError("graph not connected")
            return await client.execute_query(query, parameters=params, plain=True)
        except Exception as exc:
            raise ViewerScopesUnavailable("graph_error") from exc

    async def app(self, org_id: str, app_id: str) -> StampApp:
        row = (await self._rows(APP, app=app_id, org=org_id))[0]
        return StampApp(str(row["type"]), bool(row["opens"]), bool(row["groupLevel"]))

    async def nodes(self, org_id: str, ids: frozenset[str]) -> dict[str, StampNode]:
        rows = await self._rows(NODES, ids=sorted(ids), org=org_id) if ids else []
        return {n.id: n for n in map(to_node, rows)}

    async def closure_step(self, org_id: str, ids: frozenset[str]) -> tuple[dict[str, StampNode], dict[str, StampApp]]:
        rows = await self._rows(STEP, ids=sorted(ids), org=org_id) if ids else []
        return {n.id: n for n in map(to_node, rows)}, step_apps(rows)

    async def record_page(self, org_id: str, app_id: str, after: str | None, limit: int) -> list[str]:
        return [str(r["id"]) for r in await self._rows(PAGE, app=app_id, org=org_id, after=after or "", limit=limit)]

    async def subtree_vrids(self, org_id: str, ids: Sequence[str]) -> list[str]:
        return (await self.subtree(org_id, ids))[1]

    async def subtree_records(self, org_id: str, ids: Sequence[str]) -> list[str]:
        return (await self.subtree(org_id, ids))[0]

    async def subtree(self, org_id: str, ids: Sequence[str]) -> tuple[list[str], list[str]]:
        if not ids:
            return [], []
        seen: set[str] = set()
        records: set[str] = set()
        vrids: set[str] = set()

        def take(rows: list[dict[str, object]]) -> list[str]:
            fresh = [str(r["id"]) for r in rows if str(r["id"]) not in seen]
            for r in rows:
                if str(r["id"]) not in seen and r["rec"]:
                    records.add(str(r["id"]))
                    if r["vrid"]:
                        vrids.add(str(r["vrid"]))
            seen.update(fresh)
            return fresh

        frontier = take(await self._rows(START, ids=sorted(set(ids)), org=org_id))
        for depth in range(1, SUBTREE_DEPTH + 2):
            if not frontier:
                break
            frontier = take(await self._rows(LEVEL, frontier=sorted(frontier), org=org_id))
            if frontier and depth > SUBTREE_DEPTH:
                raise ViewerScopesUnavailable("subtree_too_deep")
        return sorted(records), sorted(vrids)


instrument_org_methods(Neo4jStampGraph)
