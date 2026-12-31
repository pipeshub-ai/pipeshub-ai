"""The access check on PostgreSQL: the rules of ``Neo4jProvider._kh_v3_accessible_rows`` over ``graph.nodes`` / ``graph.edges``.

A target is admitted by the first arm that holds (app itself, KB record, declared scope, walk up to the app, seed, below a seed). Each
walk goes up from the targets a level at a time with single-table lookups (edges by the key, nodes by primary key), so its cost follows
depth, not fan-out, and no plan depends on table statistics. Every statement binds the org first, so row-level security and the primary
keys see it.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import AccessLimit
from app.models.permission import ORG_SHARE_PERMISSION_TYPES
from app.services.graph_db.common.app_opens import app_opens
from app.services.graph_db.common.containment import CONTAINMENT_RELATIONS
from app.services.graph_db.common.push_door import CUSTOM_SOURCE_TYPE
from app.services.graph_db.postgres.base import _doc, _pgbool
from app.services.graph_db.postgres.kg.reader import seeks

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Iterable,
        Mapping,
        Sequence,
    )

    from app.core.db import Tx

MAX_HOPS = 50  # ACCESS_WALK_MAX_DEPTH of the interface


class ReachOverflow(Exception):
    """A bounded read (``record_filter_readable``) reached more than its cap: the caller answers incomplete."""


# The memory bound of a bounded walk (``record_filter_readable``), never compared with the answer's ceiling: the groups (and other nodes that are not
# records the search reads) it holds, one hop's frontier, and the rows of one statement or page. 100k nodes are about 25 MB, as ``dated_scope.READ_BUDGET_FACTOR``
# notes. The records the search reads are counted against the ceiling after the search's filters (``keep``), page by page.
WALK_NODE_BOUND = 100_000
WALK_WORK_FACTOR = 20      # the rows a bounded walk reads in all, in multiples of its node bound (a walk whose paths converge reads nodes again)


def over_cap(cap: int | None, n: int) -> None:
    if cap is not None and n > cap:
        raise ReachOverflow()
PAG = "PARENT_AND_GRANT"
# The nodes a PERMISSION edge can come from and grant to a user: Neo4j matches a grantee by these labels, so an edge out of any other node is not one.
# A SourceAccount's edge grants only through a link, so it is read by collection and id (``Grants``' linked holders), never by a bare id.
PRINCIPALS = ["users", "groups", "roles", "teams", "organizations"]
# What an authenticatedAs link may point at: a User (the account a connector was authenticated as) or a SourceAccount (one account of a source
# directory). Either one's grants and badges reach the linked user inside the link's connector only.
SOURCE_ACCOUNT_COLLS = ("users", "sourceAccounts")
# The collections a holder's permission edge is read from: the principals and the source accounts a link names (told apart in ``Grants.see``).
HOLDER_COLLS = [*PRINCIPALS, "sourceAccounts"]


def app_of_no_other_org(a: str, org: str) -> str:
    """App ``a``, which ``org`` links, does not name another org. An org's links are in its own partition here, so one that names none is ``org``'s."""
    return f"coalesce({a}.doc->>'orgId', '') IN ('', {org})"


def app_of_org(a: str, org: str) -> str:
    """Whether app ``a`` (alias of a graph.nodes row) is org ``org``'s: its orgId names that org, or it has none (one the orgId backfill could
    not stamp) and that org links it (an orgAppRelation edge), as the connector list reads it. An orgId naming another org never is. The
    edge is read in the app's own org partition, so it plays the part of ``aql_app_in_org`` / ``cypher_app_in_org`` (org_scope.py)."""
    return (f"({a}.doc->>'orgId' = {org} OR (coalesce({a}.doc->>'orgId', '') = '' AND EXISTS (SELECT 1 FROM graph.edges kh_oa"
            f" WHERE kh_oa.org_id = {a}.org_id AND kh_oa.coll = 'orgAppRelation' AND kh_oa.from_coll = 'organizations' AND kh_oa.from_id = {org}"
            f" AND kh_oa.to_coll = 'apps' AND kh_oa.to_id = {a}.id)))")


def door(a: str, org: str, user_key: str) -> str:
    """``common/push_door.py``: a custom source's grants (app alias ``a``) count for the user (node id ``user_key``) only while their
    door is open. Never null; no user row, no door."""
    return (f"(upper(coalesce({a}.doc->>'type', '')) <> '{CUSTOM_SOURCE_TYPE}' OR EXISTS (SELECT 1 FROM graph.nodes du"
            f" WHERE du.org_id = {org} AND du.coll = 'users' AND du.id = {user_key}"
            f" AND du.doc->>'pushOpenFor' = du.doc->>'userId' AND du.doc->>'userId' <> ''))")


def app_unlimited(a: str, org: str, user_key: str) -> str:
    """App ``a`` has no access limit, so its grants decide, and its door does not refuse the user."""
    return f"{a}.doc->>'accessLimit' IS NULL AND {door(a, org, user_key)}"


def _creator_limit_admits(a: str, user_id: str) -> str:
    return f"({a}.doc->>'accessLimit' = '{AccessLimit.CREATOR.value}' AND {a}.doc->>'createdBy' = {user_id})"


def links_count(a: str, org: str, user_id: str, user_key: str) -> str:
    """Whether the user's (SQL ``user_id``, a ``userId``) links to app ``a`` count at the connector gate: it is not limited, or it is limited to its
    creator and the user is that creator. The limit takes everyone else out and adds nobody: a creator without a link stays out. No link to a custom
    source counts for a user (node id ``user_key``) whose door is closed (``door``). As ArangoDB's
    ``_aql_links_count`` and Neo4j's ``_cypher_links_count``."""
    return f"(({a}.doc->>'accessLimit' IS NULL OR {_creator_limit_admits(a, user_id)}) AND {door(a, org, user_key)})"


def limit_admits(a: str, org: str, user_id: str, user_key: str) -> str:
    """Whether the limit of a limited app (alias ``a``, ``accessLimit`` not null) names the user: CREATOR only the user whose ``userId`` (SQL ``user_id``)
    is the app's ``createdBy``, ORG as ``org_limit_admits``. Any other value names nobody; so does a NULL comparison. A cleared limit is stored null or
    removed, and ``->>`` reads both as NULL. It decides who is shown the connector itself; its content is behind the gate, where a creator also needs a
    link (``links_count``). A custom source names nobody whose door is closed (``door``). As ArangoDB's ``_aql_limit_admits`` and Neo4j's ``_cypher_limit_admits``."""
    return f"(({_creator_limit_admits(a, user_id)} AND {door(a, org, user_key)}) OR {org_limit_admits(a, org, user_key)})"


def org_limit_admits(a: str, org: str, user_key: str) -> str:
    """Whether app ``a``, limited to ORG, lets the user through, whatever links exist: every member of the app's own org (the user, node id ``user_key``,
    has a belongsTo edge of entityType ORGANIZATION to the organization whose id is the app's ``orgId``) whose door is not closed (``door``)."""
    return (f"({door(a, org, user_key)} AND {a}.doc->>'accessLimit' = '{AccessLimit.ORG.value}' AND EXISTS (SELECT 1 FROM graph.edges lb"
            f" JOIN graph.nodes lo ON lo.org_id = lb.org_id AND lo.coll = 'organizations' AND lo.id = lb.to_id"
            f" WHERE lb.org_id = {org} AND lb.coll = 'belongsTo' AND lb.from_coll = 'users' AND lb.from_id = {user_key} AND lb.to_coll = 'organizations'"
            f" AND lb.to_id = {a}.doc->>'orgId' AND lb.doc->>'entityType' = 'ORGANIZATION'))")


_DECLARED_BOUND = 100000        # the rows of graph.declared_record_groups: a read that reaches it may be partial


async def _declared_groups(tx: Tx, org: str, app_id: str) -> list[str]:
    """The ids of the connector's live record groups that declare their own permission model: the vetted read of graph_0009, or the statement for a connector id out of
    its bounds or a read that reached its bound."""
    if 0 < len(app_id) <= 200:
        row = await tx.fetchrow("""/* pipeshub:graph.declared_record_groups */ WITH f AS MATERIALIZED (SELECT node_id, is_deleted FROM graph.declared_record_groups($1))
            SELECT (SELECT count(*) FROM f) AS read, array(SELECT node_id FROM f WHERE NOT coalesce(is_deleted::boolean, false) ORDER BY node_id) AS ids""", app_id)
        if row["read"] < _DECLARED_BOUND:
            return list(row["ids"])
    return [r["id"] for r in await tx.fetch("""/* pipeshub:graph.access_declared_groups */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'recordGroups'
        AND doc->>'connectorId' = $2 AND doc->>'permissionModel' = 'RECORD_GROUP_LEVEL' AND NOT coalesce((doc->>'isDeleted')::boolean, false)""", org, app_id)]


# The access check reads these keys of a target's document, and only these: the statements below send them, not the whole document, which Python would decode
_VRID_SQL = ("/* pipeshub:graph.records_by_virtual_id */ SELECT node_id, jsonb_build_object('accessRule', doc->'accessRule', 'connectorId', doc->'connectorId', 'isDeleted', doc->'isDeleted', 'isDeletedAtSource', doc->'isDeletedAtSource', 'isPlaceholder', doc->'isPlaceholder', 'origin', doc->'origin', 'virtualRecordId', doc->'virtualRecordId', 'indexingStatus', doc->'indexingStatus', 'hasIndexedCopy', doc->'hasIndexedCopy', 'isInternal', doc->'isInternal', 'connectorName', doc->'connectorName', 'recordType', doc->'recordType') AS doc, doc->>'connectorId' AS app_id, "
             "ARRAY(SELECT e.to_id FROM graph.edges e WHERE e.org_id = $2 AND e.coll = 'belongsTo' AND e.from_coll = 'records' AND e.from_id = r.node_id AND e.to_coll = 'recordGroups') AS groups "
             "FROM graph.records_by_virtual_id($1::text[]) r")       # the vetted read of graph_0004
_VRID_PAGE = 5000
_VRID_IDS = 1000        # the most ids the vetted read takes in one call

_VRID_IDS_SQL = "/* pipeshub:graph.records_by_virtual_id */ SELECT node_id FROM graph.records_by_virtual_id($1::text[])"     # the ids alone


async def record_ids_by_virtual_id(tx: Tx, vrids: Sequence[str]) -> list[str] | None:
    """The ids of the records that carry these virtual record ids, through the vetted read (an index probe per id, a page of
    ``_VRID_IDS`` ids per call), or None where it cannot answer whole (an id over 200 characters, or a page reaching its row cap)."""
    uniq = list(dict.fromkeys(vrids))
    if not all(0 < len(v) <= 200 for v in uniq):
        return None
    ids: set[str] = set()
    for k in range(0, len(uniq), _VRID_IDS):
        raw = await tx.fetch(_VRID_IDS_SQL, uniq[k:k + _VRID_IDS])
        if len(raw) >= _VRID_PAGE:
            return None
        ids.update(r["node_id"] for r in raw)
    return sorted(ids)


_TARGETS_SQL = """/* pipeshub:graph.access_targets */ SELECT t.coll, t.id, jsonb_build_object('accessRule', t.doc->'accessRule', 'connectorId', t.doc->'connectorId', 'isDeleted', t.doc->'isDeleted', 'isPlaceholder', t.doc->'isPlaceholder', 'origin', t.doc->'origin', 'virtualRecordId', t.doc->'virtualRecordId', 'indexingStatus', t.doc->'indexingStatus', 'hasIndexedCopy', t.doc->'hasIndexedCopy', 'isInternal', t.doc->'isInternal', 'connectorName', t.doc->'connectorName', 'recordType', t.doc->'recordType') AS doc, CASE WHEN t.coll = 'apps' THEN t.id ELSE t.doc->>'connectorId' END AS app_id__GROUPS__
    FROM graph.nodes t
    WHERE t.org_id = $1 AND t.doc->>'orgId' = $1 AND NOT coalesce((t.doc->>'isDeleted')::boolean, false)
      AND (NOT coalesce((t.doc->>'isPlaceholder')::boolean, false) OR t.id = ANY($2::text[]))
      AND NOT coalesce((t.doc->>'isDeletedAtSource')::boolean, false)
      AND t.coll IN ('records', 'recordGroups', 'apps') AND t.id = ANY($2::text[])"""
# the same with each target's record groups (what ``shape`` reads), for targets that are admitted already
_ADMITTED_SQL = _TARGETS_SQL.replace("access_targets */", "access_admitted */").replace("__GROUPS__", """,
    ARRAY(SELECT e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.from_coll = t.coll AND e.from_id = t.id AND e.to_coll = 'recordGroups') AS groups""")
_TARGETS_SQL = _TARGETS_SQL.replace("__GROUPS__", "")
_HIER_TYPES = list(CONTAINMENT_RELATIONS)
_CHUNK = 10_000


PREFETCH_MAX = 5_000        # nodes one check's prefetch reads up the hierarchy at most; past it the walks read level by level, as without it. Measured at 10M records over
# the listing, browse and navigate paths: p99 1,191 nodes a check, max 2,431, so this holds every one measured with room, and a check past it wastes at most this read
# What the walks up of one check (``_up``: ``_parents``, ``_info``, ``_inherit_pairs``, ``Grants.see``) read, read once for every node above the check's starts: each start and
# everything above it over hierarchy edges (the starts' own record groups too), and per node what each of those reads asks of it, read the same way (each a seek on a key,
# fenced by OFFSET 0, as ``CHILDREN`` reads going down). The recursion keeps a node once (a cycle ends there); the outer LIMIT stops it at PREFETCH_MAX + 1 nodes.
# An edge is read as a range of one id in its index's order, under kg.reader.seeks: as an equality, on an org the statistics do not know yet (just loaded), the planner took
# whichever index of the org was the shallowest and read all the org's edges for each node, 9.5 million rows for 300 records of a group of 6,300.
PREFETCH = """/* pipeshub:graph.access_prefetch */ WITH RECURSIVE s(c, i) AS (SELECT * FROM unnest($2::text[], $3::text[])
        UNION SELECT 'recordGroups', b.to_id FROM unnest($2::text[], $3::text[]) AS q(c, i) CROSS JOIN LATERAL (SELECT b.to_id FROM graph.edges b WHERE b.org_id = $1
          AND b.coll = 'belongsTo' AND b.from_id >= q.i AND b.from_id <= q.i AND b.from_coll = q.c AND b.to_coll = 'recordGroups' ORDER BY b.from_id OFFSET 0) b),
    up(c, i) AS (SELECT c, i FROM s
        UNION SELECT e.from_coll, e.from_id FROM up u CROSS JOIN LATERAL (SELECT e.from_coll, e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations'
          AND e.to_id >= u.i AND e.to_id <= u.i AND e.doc->>'relationshipType' = ANY($4::text[]) ORDER BY e.to_id OFFSET 0) e),
    n AS MATERIALIZED (SELECT c, i FROM up LIMIT $7)
SELECT n.c, n.i, x.cid, x.deleted, x.rule, x.model,
    (SELECT coalesce(json_agg(json_build_array(e.from_coll, e.from_id, e.to_coll)), '[]')::text FROM (SELECT * FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations'
       AND e.to_id >= n.i AND e.to_id <= n.i AND e.doc->>'relationshipType' = ANY($4::text[]) ORDER BY e.to_id OFFSET 0) e) AS parents,
    (SELECT coalesce(json_agg(json_build_array(h.from_coll, h.to_coll, h.to_id)), '[]')::text FROM (SELECT * FROM graph.edges h WHERE h.org_id = $1 AND h.coll = 'inheritPermissions'
       AND h.from_id >= n.i AND h.from_id <= n.i ORDER BY h.from_id OFFSET 0) h) AS inherits,
    CASE WHEN $5::text[] IS NOT NULL THEN (SELECT coalesce(json_agg(json_build_array(e.from_coll, e.from_id, e.to_coll, e.to_id, e.doc->>'type')), '[]')::text FROM graph.edges e
       WHERE e.org_id = $1 AND e.coll = 'permission' AND e.to_id = n.i AND e.from_id = ANY($5::text[]) AND e.from_coll = ANY($6::text[])
         AND e.to_coll IN ('records', 'recordGroups')) END AS grants
FROM n LEFT JOIN LATERAL (SELECT t.doc->>'connectorId' AS cid,
    coalesce((t.doc->>'isDeleted')::boolean, false) OR coalesce((t.doc->>'isDeletedAtSource')::boolean, false) AS deleted, coalesce(t.doc->>'accessRule', 'OPEN') AS rule,
    t.doc->>'permissionModel' AS model FROM graph.nodes t WHERE t.org_id = $1 AND t.coll = n.c AND t.id = n.i OFFSET 0) x ON true"""


class Prefetch:
    """What :data:`PREFETCH` read for one check, in its snapshot, answering the walks' reads for the nodes it covers. A read covers a node only as that read asks of it:
    parents, inherit edges and grants are read by id (every collection, as ``_parents``, ``_inherit_pairs`` and ``Grants.see`` read them), node info by the node, and grants
    only for the holders they were read for. Anything it does not cover is read from the database as before, so the cache can save statements but never change an answer."""

    def __init__(self, tx: Tx, holders: list[str] | None) -> None:
        self.tx, self.holders = tx, holders
        self.info: dict[Node, dict[str, Any] | None] = {}          # None: the node is not in the graph
        self.parents: dict[str, list[tuple[str, str, str]]] = {}   # to_id -> (from_coll, from_id, to_coll) of its hierarchy edges
        self.inherits: dict[str, list[tuple[str, str, str]]] = {}  # from_id -> (from_coll, to_coll, to_id)
        self.grants: dict[str, list[tuple[str, str, str, str, str | None]]] = {}   # to_id -> permission edges from ``holders``

    @staticmethod
    def of(tx: Tx) -> Prefetch | None:
        pf = getattr(tx, "access_prefetch", None)
        return pf if pf is not None and pf.tx is tx else None


async def _prefetch(tx: Tx, org: str, starts: list[Node], holders: list[str] | None) -> Prefetch | None:
    """Read :data:`PREFETCH` for the starts, in a snapshot unit only (a unit reading at each statement reads each level at its own commit, as the walks always did)."""
    if not starts or PREFETCH_MAX <= 0 or not getattr(tx, "snapshot", False):
        return None
    async with seeks(tx):
        rows = await tx.fetch(PREFETCH, org, [c for c, _ in starts], [i for _, i in starts], _HIER_TYPES, holders, HOLDER_COLLS, PREFETCH_MAX + 1)
    if len(rows) > PREFETCH_MAX:
        return None
    pf = Prefetch(tx, holders)
    for r in rows:
        pf.info[(r["c"], r["i"])] = None if r["rule"] is None else {"coll": r["c"], "cid": r["cid"], "deleted": r["deleted"], "rule": r["rule"], "model": r["model"]}
        pf.parents[r["i"]] = [tuple(x) for x in json.loads(r["parents"])]
        pf.inherits[r["i"]] = [tuple(x) for x in json.loads(r["inherits"])]
        if r["grants"] is not None:
            pf.grants[r["i"]] = [tuple(x) for x in json.loads(r["grants"])]
    return pf


_NODE_INFO_COLUMNS = """n.doc->>'connectorId' AS cid,
    coalesce((n.doc->>'isDeleted')::boolean, false) OR coalesce((n.doc->>'isDeletedAtSource')::boolean, false) AS deleted,
    coalesce(n.doc->>'accessRule', 'OPEN') AS rule, n.doc->>'permissionModel' AS model"""
# connectorId, deletion and access rule of nodes, every collection in one statement: each node by its primary key (LATERAL ... OFFSET 0), read under kg.reader.seeks: on a leaf
# whose statistics do not know the org, the planner otherwise scans the whole leaf once per node.
NODE_INFO = """/* pipeshub:graph.access_node_info */ SELECT k.c AS coll, n.id, __COLUMNS__
    FROM unnest($2::text[], $3::text[]) AS k(c, i) CROSS JOIN LATERAL (SELECT n.id, n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = k.c AND n.id = k.i OFFSET 0) n""".replace("__COLUMNS__", _NODE_INFO_COLUMNS)


# The permission edges from ``$3`` (of the collections ``$4``) to the nodes ``$2``. The second form also reads each node granted, as ``NODE_INFO`` does (``rule`` NULL: not in the
# graph): for a unit that already runs under kg.reader.seeks, so no plan of it depends on statistics.
GRANTS_OF = """/* pipeshub:graph.access_grants_of */ SELECT e.from_coll, e.from_id, e.to_coll, e.to_id, e.doc->>'type' AS t FROM graph.edges e
    WHERE e.org_id = $1 AND e.coll = 'permission' AND e.to_id = ANY($2::text[]) AND e.from_id = ANY($3::text[]) AND e.from_coll = ANY($4::text[])
      AND e.to_coll IN ('records', 'recordGroups')"""
GRANTS_OF_INFO = GRANTS_OF.replace(" AS t FROM graph.edges e", """ AS t, i.cid, i.deleted, i.rule, i.model FROM graph.edges e
    LEFT JOIN LATERAL (SELECT __COLUMNS__ FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = e.to_coll AND n.id = e.to_id OFFSET 0) i ON true""").replace("__COLUMNS__", _NODE_INFO_COLUMNS)


def _known(tx: Tx) -> dict[Node, dict[str, Any] | None] | None:
    """The node info one access check has read, in a snapshot unit (``accessible_rows`` holds it for the check, as its prefetch): each node is read once by all the check's
    walks, not once per level and walk and again for its grants. None otherwise: a unit that reads at each statement reads each level at its own commit, as before."""
    return getattr(tx, "access_known", None)


async def _info(tx: Tx, org: str, nodes: list[tuple[str, str]], known: dict[Node, dict[str, Any] | None] | None = None) -> dict[tuple[str, str], dict[str, Any]]:
    """connectorId, deletion and access rule of nodes (a node not in the graph is left out). ``known`` (by default the check's, :func:`_known`) holds what was read already
    (None: not in the graph) and takes what this call reads."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    known = _known(tx) if known is None else known
    if known is None:
        known = {}
    pf = Prefetch.of(tx)
    left = []
    for n in dict.fromkeys(nodes):
        if n in known:
            v = known[n]
        elif pf is not None and n in pf.info:
            v = pf.info[n]
        else:
            left.append(n)
            continue
        if v is not None:
            out[n] = dict(v)
    if not left:
        return out
    async with seeks(tx):
        for k in range(0, len(left), _CHUNK):
            part = left[k:k + _CHUNK]
            for n in part:
                known[n] = None
            for r in await tx.fetch(NODE_INFO, org, [c for c, _ in part], [i for _, i in part]):
                known[(r["coll"], r["id"])] = v = {"coll": r["coll"], "cid": r["cid"], "deleted": r["deleted"], "rule": r["rule"], "model": r["model"]}
                out[(r["coll"], r["id"])] = dict(v)
    return out


class LinkedHolders(set):
    """The (collection, id) of the source accounts the viewer is linked to in one connector, and, once a check met a node of that connector (:meth:`Grants.see`), of the groups, roles
    and teams they are members of: every one (``groups_read``), or, of an account in more than :data:`LINKED_WHOLE_MAX`, those that hold a grant on the nodes met. One access's
    checks share it, so they are read once: an administrator can be linked in every connector, each account with thousands of groups, and a page is of one connector."""
    groups_read = False


# The groups, roles and teams (nodes of the graph) that the source accounts ``$3``-``$5`` (connector, collection, id) hold a USER permission on, for the accounts of the connectors of
# the nodes ``$2`` (records and groups, by id) alone; none: a row of the account alone. Every one of an account in at most ``$6``. Of an account in more (``many``), those that hold a
# grant on one of these nodes: no other can answer for them, a node is shared with a few, and 1,944 groups of an administrator's account read from a disk took 0.65 s of a page's 0.8 s.
# Every read is a seek by key. An account is looked for in a group by the edge's own key, the one index with the order asked for (``ORDER BY b.ekey``): by the target's index, a
# group's every member would be read.
LINKED_GROUPS = """/* pipeshub:graph.access_linked_groups */ WITH n AS MATERIALIZED (SELECT k.coll, q.id, n.cid FROM unnest($2::text[]) q(id) CROSS JOIN (VALUES ('records'), ('recordGroups')) k(coll)
        CROSS JOIN LATERAL (SELECT n.doc->>'connectorId' AS cid FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = k.coll AND n.id = q.id OFFSET 0) n),
    a AS MATERIALIZED (SELECT a.*, (SELECT count(*) FROM (SELECT 1 FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'permission' AND b.from_coll = a.coll AND b.from_id = a.id
        AND b.to_coll IN ('groups', 'roles', 'teams') LIMIT $6 + 1) b) > $6 AS many FROM unnest($3::text[], $4::text[], $5::text[]) a(cid, coll, id) WHERE a.cid IN (SELECT n.cid FROM n))
    SELECT a.cid, a.many, g.coll AS to_coll, g.id AS to_id FROM a LEFT JOIN LATERAL (
        SELECT b.to_coll AS coll, b.to_id AS id FROM graph.edges b WHERE NOT a.many AND b.org_id = $1 AND b.coll = 'permission' AND b.from_coll = a.coll AND b.from_id = a.id
          AND b.to_coll IN ('groups', 'roles', 'teams') AND b.doc->>'type' = 'USER'
        UNION ALL SELECT h.coll, h.id FROM (SELECT DISTINCT e.from_coll AS coll, e.from_id AS id FROM n CROSS JOIN LATERAL (SELECT e.from_coll, e.from_id FROM graph.edges e
            WHERE e.org_id = $1 AND e.coll = 'permission' AND e.to_coll = n.coll AND e.to_id = n.id AND e.from_coll IN ('groups', 'roles', 'teams') OFFSET 0) e WHERE a.many AND n.cid = a.cid) h
          CROSS JOIN LATERAL (SELECT 1 FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'permission' AND b.from_coll = a.coll AND b.from_id = a.id AND b.to_coll = h.coll
            AND b.to_id = h.id AND b.doc->>'type' = 'USER' ORDER BY b.ekey LIMIT 1) b) g
      ON EXISTS (SELECT 1 FROM graph.nodes x WHERE x.org_id = $1 AND x.coll = g.coll AND x.id = g.id OFFSET 0)"""
LINKED_WHOLE_MAX = 100


class Grants(set):
    """The ids of the records and groups granted to the viewer, as the check tests them. Built from ``by_connector`` it holds every grant. Built from a gate alone
    (``linked`` in the access, no ``by_connector``: per connector, :class:`LinkedHolders`) it starts empty and :meth:`see`
    reads the permission edges of the nodes the check meets, so a check costs the nodes it decides, not every grant the viewer holds. It then answers only for
    nodes it has seen; every membership test of the check follows a :meth:`see` of that node."""

    def __init__(self, ids: Iterable[str] = (), *, grantees: list[str] | None = None, gated: list[str] = (), linked: dict[str, LinkedHolders] | None = None) -> None:
        super().__init__(ids)
        self.probing = grantees is not None
        self._grantees, self._gated = set(grantees or ()), set(gated)
        self._linked = linked or {}
        self._seen: set[str] = set()

    def holders(self) -> list[str]:
        """The principals whose permission edges :meth:`see` reads."""
        return sorted({*self._grantees, *(h for hs in self._linked.values() for _, h in hs)})

    async def _read_groups(self, tx: Tx, org: str, ids: list[str]) -> None:
        """Read the groups of the source accounts linked in the connectors of these nodes, where no check of this access has read every one: they hold nothing on a node of another
        connector."""
        left = [(c, coll, i) for c, hs in self._linked.items() if not hs.groups_read for coll, i in hs if coll in SOURCE_ACCOUNT_COLLS]      # not the groups read for other nodes
        found: dict[str, set[Node]] = {}
        some: set[str] = set()          # the connectors of which only the groups these nodes are shared with were read
        for k in range(0, len(ids) if left else 0, _CHUNK):
            async with seeks(tx):
                for r in await tx.fetch(LINKED_GROUPS, org, ids[k:k + _CHUNK], *(list(x) for x in zip(*left, strict=True)), LINKED_WHOLE_MAX):
                    found.setdefault(r["cid"], set()).update([(r["to_coll"], r["to_id"])] if r["to_id"] is not None else ())
                    some.update([r["cid"]] if r["many"] else ())
        for c, groups in found.items():
            self._linked[c] |= groups
            self._linked[c].groups_read = c not in some

    async def see(self, tx: Tx, org: str, ids: Iterable[str]) -> None:
        """Read whether these nodes are granted (``granted_targets``'s rules per node: a live record or group of a gated connector, an organisation's edge only when its
        type shares with the organisation, a source account's grants only inside its own connector)."""
        if not self.probing:
            return
        new = [i for i in dict.fromkeys(ids) if i not in self._seen]
        self._seen.update(new)
        await self._read_groups(tx, org, new)
        holders = self.holders()
        if not new or not holders:
            return
        hits: dict[Node, set[str]] = {}         # node -> the connectors it may be granted in
        edges: list[Any] = []
        pf = Prefetch.of(tx)
        if pf is not None and pf.holders == holders:
            edges += [{"from_coll": fc, "from_id": fi, "to_coll": tc, "to_id": ti, "t": t} for i in new if i in pf.grants for fc, fi, tc, ti, t in pf.grants[i]]
            new = [i for i in new if i not in pf.grants]
        known, with_info = _known(tx), getattr(tx, "seeks_held", False)
        if known is None and with_info:
            known = {}
        for k in range(0, len(new), _CHUNK):
            got = await tx.fetch(GRANTS_OF_INFO if with_info else GRANTS_OF, org, new[k:k + _CHUNK], holders, HOLDER_COLLS)
            if with_info:
                known.update({(r["to_coll"], r["to_id"]): None if r["rule"] is None else {"coll": r["to_coll"], "cid": r["cid"], "deleted": r["deleted"], "rule": r["rule"],
                                                                                          "model": r["model"]} for r in got})
            edges += got
        for r in edges:
            org_edge = r["from_coll"] == "organizations"
            cids = hits.setdefault((r["to_coll"], r["to_id"]), set())
            # a grantee by its id in the principals' collections; a linked holder by (collection, id), so a node sharing another's id holds nothing
            if r["from_coll"] in PRINCIPALS and r["from_id"] in self._grantees and (not org_edge or r["t"] in ORG_SHARE_PERMISSION_TYPES):
                cids |= self._gated
            if not org_edge:
                cids |= {c for c, hs in self._linked.items() if (r["from_coll"], r["from_id"]) in hs}
        for (_, i), v in (await _info(tx, org, [n for n, cids in hits.items() if cids], known)).items():
            if v["cid"] and not v["deleted"] and v["cid"] in hits[(v["coll"], i)]:
                self.add(i)


def grants_of(access: dict[str, Any]) -> Grants:
    """The check's grants for this access: every grant of ``by_connector``, or read per node for a gate that carries ``linked`` (the source accounts' holders by connector)."""
    if access.get("by_connector") is not None:
        return Grants(g for ids in access["by_connector"].values() for g in ids)
    return Grants(grantees=list(access["grantee_ids"]), gated=list(access["gated_app_ids"]), linked=access["linked"])


async def granted_targets(tx: Tx, org: str, from_ids: list[str], org_types: list[str]) -> dict[str, list[str]]:
    """connectorId -> ids of the live records and groups that ``from_ids`` hold a permission edge to (an edge from an organization counts when its
    type is in ``org_types``): the edges by the key, then the nodes by primary key."""
    if not from_ids:
        return {}
    targets: set[tuple[str, str]] = set()
    for r in await tx.fetch("""/* pipeshub:graph.access_grant_edges */ SELECT e.from_coll, e.to_coll, e.to_id, e.doc->>'type' AS t FROM graph.edges e WHERE e.org_id = $1
        AND e.coll = 'permission' AND e.from_id = ANY($2::text[]) AND e.from_coll = ANY($3::text[]) AND e.to_coll IN ('records', 'recordGroups')""",
                              org, from_ids, PRINCIPALS):
        if r["from_coll"] != "organizations" or r["t"] in org_types:
            targets.add((r["to_coll"], r["to_id"]))
    out: dict[str, list[str]] = {}
    for (_, i), v in (await _info(tx, org, list(targets))).items():
        if v["cid"] and not v["deleted"]:
            out.setdefault(v["cid"], []).append(i)
    return out



def _walk_app(*, opens: bool, granted: set[str]) -> Callable[[str, bool, dict[str, Any]], bool]:
    def ok(cid: str, inh: bool, info: dict[str, Any]) -> bool:
        rule = info["rule"]
        return not info["deleted"] and (opens or (inh and rule in ("STRICT", "OPEN"))
                                        or (cid in granted and ((inh and rule in ("RESTRICTED", PAG)) or rule in ("STRICT", "OPEN"))))
    return ok


def _walk_seed(granted: set[str]) -> Callable[[str, bool, dict[str, Any]], bool]:
    def ok(cid: str, inh: bool, info: dict[str, Any]) -> bool:
        rule = info["rule"]
        return not info["deleted"] and ((rule == "OPEN" and (inh or cid in granted)) or (rule == PAG and inh and cid in granted))
    return ok



# ---- the walks up, one statement per level -----------------------------------------------------------------------------
# The three questions the per-candidate arms ask (reach the app, find the declaring group, find the seed below) are answered by walking up from
# each candidate, a level at a time, with single-table lookups (edges by the key, nodes by primary key). The reads that join a node to each row (``PARENTS``,
# ``NODE_INFO``) run under kg.reader.seeks, so their plan does not depend on table statistics either.
Node = tuple[str, str]


# The hierarchy parents of nodes ``$2``, each with its node info as ``NODE_INFO`` reads it (the parent by its primary key; ``found`` false: not in the graph), so a walk
# learns the nodes of its next level with the edges that lead there instead of in a statement of their own.
PARENTS = """/* pipeshub:graph.access_parents */ SELECT e.from_coll, e.from_id, e.to_coll, e.to_id, p.id IS NOT NULL AS found, p.doc->>'connectorId' AS cid,
    coalesce((p.doc->>'isDeleted')::boolean, false) OR coalesce((p.doc->>'isDeletedAtSource')::boolean, false) AS deleted, coalesce(p.doc->>'accessRule', 'OPEN') AS rule, p.doc->>'permissionModel' AS model
    FROM graph.edges e LEFT JOIN LATERAL (SELECT n.id, n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = e.from_coll AND n.id = e.from_id OFFSET 0) p ON true
    WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.to_id = ANY($2::text[]) AND e.doc->>'relationshipType' = ANY($3::text[])"""


async def _parents(tx: Tx, org: str, curs: list[Node], only: tuple[str, str] | None = None, known: dict[Node, dict[str, Any] | None] | None = None) -> dict[Node, list[Node]]:
    """Hierarchy parents of each node; ``only`` = (parent collection, child collection) restricts the edges. The parents' node info goes into ``known`` (as ``_info``'s)."""
    want = set(curs)
    out: dict[Node, list[Node]] = {}
    ids = list(dict.fromkeys(i for _, i in curs))
    edges: list[Any] = []
    pf = Prefetch.of(tx)
    if pf is not None:
        edges += [{"from_coll": fc, "from_id": fi, "to_coll": tc, "to_id": i} for i in ids if i in pf.parents for fc, fi, tc in pf.parents[i]]
        ids = [i for i in ids if i not in pf.parents]
    if ids:
        async with seeks(tx):
            for k in range(0, len(ids), _CHUNK):
                rows = await tx.fetch(PARENTS, org, ids[k:k + _CHUNK], _HIER_TYPES)
                edges += rows
                if known is not None:
                    for r in rows:
                        known.setdefault((r["from_coll"], r["from_id"]), {"coll": r["from_coll"], "cid": r["cid"], "deleted": r["deleted"], "rule": r["rule"],
                                                                           "model": r["model"]} if r["found"] else None)
    for r in edges:
        child = (r["to_coll"], r["to_id"])
        if child in want and (only is None or (r["from_coll"], r["to_coll"]) == only):
            out.setdefault(child, []).append((r["from_coll"], r["from_id"]))
    return out


async def _inherit_pairs(tx: Tx, org: str, curs: list[Node]) -> set[tuple[Node, Node]]:
    out: set[tuple[Node, Node]] = set()
    ids = list(dict.fromkeys(i for _, i in curs))
    pf = Prefetch.of(tx)
    if pf is not None:
        out |= {((fc, i), (tc, ti)) for i in ids if i in pf.inherits for fc, tc, ti in pf.inherits[i]}
        ids = [i for i in ids if i not in pf.inherits]
    for k in range(0, len(ids), _CHUNK):
        for r in await tx.fetch("""/* pipeshub:graph.access_inherit_pairs */ SELECT i.from_coll, i.from_id, i.to_coll, i.to_id FROM graph.edges i WHERE i.org_id = $1
            AND i.coll = 'inheritPermissions' AND i.from_id = ANY($2::text[])""", org, ids[k:k + _CHUNK]):
            out.add(((r["from_coll"], r["from_id"]), (r["to_coll"], r["to_id"])))
    return out


async def _up(tx: Tx, org: str, starts: list[tuple[str, Node]], step: Callable[..., bool], visit: Callable[[str, Node, int], None],
              only: tuple[str, str] | None = None, *, parents_must_exist: bool = True, grants: Grants | None = None) -> None:
    """From each start (sid, node) up the hierarchy. ``step(sid, cur, cur_info, inherits, parent, parent_info)`` says whether to go from ``cur`` to
    ``parent``; ``visit(sid, node, depth)`` sees every node reached, the start included. ``grants`` sees each level's nodes before they are stepped or visited."""
    seen: set[tuple[str, Node]] = set(starts)
    known = _known(tx)
    for sid, n in starts:
        visit(sid, n, 0)
    frontier = list(seen)
    for depth in range(1, MAX_HOPS + 1):
        if not frontier:
            break
        curs = list({n for _, n in frontier})
        parents = await _parents(tx, org, curs, only, known)
        every = list({*curs, *(p for ps in parents.values() for p in ps)})
        info = await _info(tx, org, every, known)
        inh = await _inherit_pairs(tx, org, curs)
        if grants is not None:
            await grants.see(tx, org, [i for _, i in every])
        nxt = []
        for sid, cur in frontier:
            ci = info.get(cur)
            if ci is None:
                continue
            for par in parents.get(cur, ()):
                pi = info.get(par)
                if (pi is None and parents_must_exist) or (sid, par) in seen or not step(sid, cur, ci, (cur, par) in inh, par, pi):
                    continue
                seen.add((sid, par))
                nxt.append((sid, par))
                visit(sid, par, depth)
        frontier = nxt


async def from_app(tx: Tx, org: str, ids: list[str], colls: list[str], appids: list[str], opens: list[bool], granted: Grants) -> list[dict[str, str]]:
    """The starts that reach their app over hops the granted-hop rule admits."""
    app_of = dict(zip(ids, appids, strict=True))
    opens_of = dict(zip(ids, opens, strict=True))
    hit: set[str] = set()

    def step(sid: str, cur: Node, ci: dict, inh: bool, par: Node, pi: dict | None) -> bool:
        app = app_of[sid]
        if par[0] == "recordGroups" and (pi or {}).get("model") == "RECORD_GROUP_LEVEL" and ((pi or {}).get("cid") or "") == app:
            return False
        return _walk_app(opens=opens_of[sid], granted=granted)(cur[1], inh, ci)

    def visit(sid: str, n: Node, depth: int) -> None:
        if depth and n == ("apps", app_of[sid]):
            hit.add(sid)

    await _up(tx, org, [(i, (c, i)) for i, c in zip(ids, colls, strict=True)], step, visit, grants=granted)
    return [{"sid": s} for s in hit]


async def declared_groups(tx: Tx, org: str, ids: list[str], colls: list[str], appids: list[str]) -> list[dict[str, str]]:
    """(start, declaring group): a group in or above the start's own groups that declares RECORD_GROUP_LEVEL for the start's app."""
    app_of = dict(zip(ids, appids, strict=True))
    starts: list[tuple[str, Node]] = [(i, ("recordGroups", i)) for i, c in zip(ids, colls, strict=True) if c == "recordGroups"]
    own = [(i, c) for i, c in zip(ids, colls, strict=True) if c != "recordGroups"]
    if own:
        by_id = dict(own)
        for k in range(0, len(own), _CHUNK):
            rows = await tx.fetch("""/* pipeshub:graph.access_own_groups */ SELECT e.from_coll, e.from_id, e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo'
                AND e.to_coll = 'recordGroups' AND e.from_id = ANY($2::text[])""", org, [i for i, _ in own[k:k + _CHUNK]])
            starts.extend((r["from_id"], ("recordGroups", r["to_id"])) for r in rows if by_id.get(r["from_id"]) == r["from_coll"])
    # a start group must exist and be live; further groups are checked when they are stepped from
    live = await _info(tx, org, list({n for _, n in starts}))
    starts = [(s, n) for s, n in starts if n in live and not live[n]["deleted"]]
    found: set[tuple[str, str]] = set()

    def visit(sid: str, n: Node, _depth: int) -> None:
        found.add((sid, n[1]))

    await _up(tx, org, starts, lambda _s, _c, ci, _i, _p, _pi: not ci["deleted"], visit, only=("recordGroups", "recordGroups"), parents_must_exist=False)
    info = await _info(tx, org, [("recordGroups", g) for _, g in found])
    return [{"sid": s, "gid": g} for s, g in found
            if (v := info.get(("recordGroups", g))) and v["cid"] == app_of[s] and v["model"] == "RECORD_GROUP_LEVEL" and not v["deleted"]]


async def below_seed(tx: Tx, org: str, ids: list[str], colls: list[str], appids: list[str], granted: Grants) -> list[dict[str, str]]:
    """(start, seed): a granted open record or group of the start's connector above it, every hop taken by ``_walk_seed``."""
    app_of = dict(zip(ids, appids, strict=True))
    reached: set[tuple[str, Node]] = set()
    walk = _walk_seed(granted)

    def visit(sid: str, n: Node, depth: int) -> None:
        if depth >= 1 and n[1] in granted and n[0] in ("records", "recordGroups"):
            reached.add((sid, n))

    await _up(tx, org, [(i, (c, i)) for i, c in zip(ids, colls, strict=True)], lambda _s, cur, ci, inh, _p, _pi: walk(cur[1], inh, ci), visit, grants=granted)
    info = await _info(tx, org, list({n for _, n in reached}))
    return [{"sid": s, "seed": n[1], "seed_coll": n[0]} for s, n in reached
            if (v := info.get(n)) and v["cid"] == app_of[s] and not v["deleted"] and v["rule"] == "OPEN"]



# The children of the frontier over hierarchy edges, with what the hop needs of each. Every read is a seek on a key, under kg.reader.seeks, so no plan depends
# on statistics: as joins, on a leaf whose statistics put the org at a row (its rows written after the last analyse), the planner read the org's nodes and
# scanned the parent's edges once per node, then the org's inherit edges once per child (seconds for a few thousand children, past the statement timeout
# for more). The children by parent in byte order (edges_by_neighbour_out, as kg.dependents reads them), each child by its primary key, its inherit edge
# to that parent by the primary key with the child as a range of one value (as hierarchy.py spells a key).
# ``open``: nothing to test on the child but that it is live. A node deleted at the source is not live to the walks up either (``NODE_INFO``).
CHILDREN_OPEN = """/* pipeshub:graph.access_children_open */ SELECT e.from_coll, e.from_id, e.to_coll, e.to_id, n.doc->>'permissionModel' AS model, n.doc->>'connectorId' AS cid
    FROM unnest($2::text[], $3::text[]) AS k(c, i) CROSS JOIN LATERAL (
      SELECT e.from_coll, e.from_id, e.to_coll, e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.from_coll = k.c
        AND e.from_id COLLATE "C" = k.i COLLATE "C" AND e.doc->>'relationshipType' = ANY($4::text[])
      ORDER BY e.from_coll, e.from_id COLLATE "C", e.to_coll COLLATE "C", e.to_id COLLATE "C" OFFSET 0) e
    CROSS JOIN LATERAL (SELECT n.id, n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = e.to_coll AND n.id = e.to_id OFFSET 0) n
    WHERE NOT coalesce((n.doc->>'isDeleted')::boolean, false) AND NOT coalesce((n.doc->>'isDeletedAtSource')::boolean, false)
    LIMIT $5"""
# The hop rule of ``$5`` on the child's rule, whether it inherits from this parent and whether it is granted (``$6``), so a child the walk cannot take is
# never read back.
CHILDREN = """/* pipeshub:graph.access_children */ SELECT e.from_coll, e.from_id, e.to_coll, e.to_id, n.doc->>'permissionModel' AS model, n.doc->>'connectorId' AS cid
    FROM unnest($2::text[], $3::text[]) AS k(c, i) CROSS JOIN LATERAL (
      SELECT e.from_coll, e.from_id, e.to_coll, e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.from_coll = k.c
        AND e.from_id COLLATE "C" = k.i COLLATE "C" AND e.doc->>'relationshipType' = ANY($4::text[])
      ORDER BY e.from_coll, e.from_id COLLATE "C", e.to_coll COLLATE "C", e.to_id COLLATE "C" OFFSET 0) e
    CROSS JOIN LATERAL (SELECT n.id, n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = e.to_coll AND n.id = e.to_id OFFSET 0) n
    LEFT JOIN LATERAL (SELECT 1 AS hit FROM graph.edges i WHERE i.org_id = $1 AND i.coll = 'inheritPermissions' AND i.from_id >= e.to_id AND i.from_id <= e.to_id
      AND i.from_coll = e.to_coll AND i.to_coll = e.from_coll AND i.to_id = e.from_id ORDER BY i.from_id LIMIT 1) i ON true
    WHERE NOT coalesce((n.doc->>'isDeleted')::boolean, false) AND NOT coalesce((n.doc->>'isDeletedAtSource')::boolean, false)
      AND CASE $5 WHEN 'app' THEN (i.hit IS NOT NULL AND coalesce(n.doc->>'accessRule', 'OPEN') IN ('STRICT', 'OPEN'))
                    OR (n.id = ANY($6::text[]) AND ((i.hit IS NOT NULL AND coalesce(n.doc->>'accessRule', 'OPEN') IN ('RESTRICTED', 'PARENT_AND_GRANT'))
                                                     OR coalesce(n.doc->>'accessRule', 'OPEN') IN ('STRICT', 'OPEN')))
                  WHEN 'seed' THEN (coalesce(n.doc->>'accessRule', 'OPEN') = 'OPEN' AND (i.hit IS NOT NULL OR n.id = ANY($6::text[])))
                    OR (n.doc->>'accessRule' = 'PARENT_AND_GRANT' AND i.hit IS NOT NULL AND n.id = ANY($6::text[]))
                  ELSE e.to_coll = 'recordGroups' END
    LIMIT $7"""


def _paged(sql: str, name: str, after: tuple[int, int], limit: int) -> str:
    """``sql`` read after a child key (``$after[0]``, ``$after[1]``: the collection and id of the last child of the previous page), in key order, ``limit`` rows (``$limit``).
    The whole read of a child (its edge, node and inherit edge, and the tests on them), the order and the limit sit in one lateral on the parent, whose edge scan gives
    that order: the page ends the scan, and only the children it reads are looked up. Ordered and limited outside it (``unnest`` gives no order), each page sorted every
    child after the key, each looked up first. Called with one parent, so the rows come out in the lateral's order."""
    key = 'AND e.from_id COLLATE "C" = k.i COLLATE "C" AND e.doc->>\'relationshipType\' = ANY($4::text[])'
    head = 'FROM unnest($2::text[], $3::text[]) AS k(c, i) CROSS JOIN LATERAL ('
    assert sql.count(key) == 1 and sql.count(f"LIMIT ${limit}") == 1 and sql.count(head) == 1
    cols, rest = sql.split(head)
    rest = (rest.replace(key, key + f' AND (e.to_coll COLLATE "C", e.to_id COLLATE "C") > (${after[0]}::text, ${after[1]}::text)')
            .replace(f"LIMIT ${limit}", f'ORDER BY e.to_coll COLLATE "C", e.to_id COLLATE "C" LIMIT ${limit}) p'))
    return f"/* {name} */ SELECT p.* {head}\n    SELECT {cols.split(' SELECT ', 1)[1]} FROM ({rest}"


# The children of one parent a page at a time, for a parent with more than a page of them: the statements above with a keyset on the child key ($8 and $9 of
# CHILDREN, $6 and $7 of CHILDREN_OPEN).
CHILDREN_PAGE = _paged(CHILDREN, "pipeshub:graph.access_children_page", (8, 9), 7)
CHILDREN_OPEN_PAGE = _paged(CHILDREN_OPEN, "pipeshub:graph.access_children_open_page", (6, 7), 5)


# Whether the child has a hierarchy parent besides this one ($4 the hierarchy types): a node with two parents is the only way a walk down reaches it twice, so the bounded walk
# (``_down_kept``) charges the rows that arrive at one. At most two of its parent edges are read, by ``edges_by_neighbour_in`` and all its key columns: the equality on each in
# its collation and the order of the whole index, fenced by ``OFFSET 0``, leave the planner no other path, so the read is the same on a leaf whose statistics predate the org's
# rows (a fresh database, or between autoanalyses), where any other form was planned by ``org_id`` alone: a scan of the org's edges for each child.
_SHARED = """, (SELECT count(*) FROM (SELECT 1 FROM graph.edges o WHERE o.org_id = $1 AND o.coll = 'nodeRelations' AND o.to_coll = e.to_coll
        AND o.to_id COLLATE "C" = e.to_id COLLATE "C" AND o.doc->>'relationshipType' = ANY($4::text[])
        ORDER BY o.to_coll, o.to_id COLLATE "C", o.from_coll COLLATE "C", o.from_id COLLATE "C" OFFSET 0 LIMIT 2) s) > 1 AS shared"""


def _with_shared(sql: str, name: str) -> str:
    """``sql`` with the ``shared`` column of the child."""
    cid = "n.doc->>'connectorId' AS cid"
    assert sql.count(cid) == 1
    return sql.replace(cid, cid + _SHARED, 1).replace("pipeshub:graph.access_children", name, 1)


CHILDREN_SHARED = _with_shared(CHILDREN, "pipeshub:graph.access_children_shared")
CHILDREN_OPEN_SHARED = _with_shared(CHILDREN_OPEN, "pipeshub:graph.access_children_open_shared")
CHILDREN_PAGE_SHARED = _with_shared(CHILDREN_PAGE, "pipeshub:graph.access_children_page_shared")
CHILDREN_OPEN_PAGE_SHARED = _with_shared(CHILDREN_OPEN_PAGE, "pipeshub:graph.access_children_open_page_shared")


async def _down(tx: Tx, org: str, starts: list[Node], mode: str, granted_l: list[str], app_id: str = "", *,
                cap: int | None = None) -> set[Node]:
    """The nodes below ``starts`` over hierarchy edges, a level at a time (``MAX_HOPS``, as the walks up). The statement holds the whole hop rule of
    ``mode`` (the child's rule, whether it inherits from its parent, whether it is granted), so a child the walk cannot take is never read back:
    ``app`` is ``_walk_app`` (not opened by the app), ``open`` is ``_walk_app`` of an app that opens everything (every live node),
    ``seed`` is ``_walk_seed``, ``group`` takes the live groups. A declared group of ``app_id`` is
    taken but not followed (its children do not reach the app through it)."""
    seen, frontier = set(starts), list(starts)
    reached: set[Node] = set()
    for _ in range(MAX_HOPS):
        if not frontier:
            break
        found: list[tuple[Node, Node, str | None, str | None]] = []
        new: set[Node] = set()
        for k in range(0, len(frontier), _CHUNK):
            pairs = frontier[k:k + _CHUNK]
            # Bounded: a statement reads at most twice the nodes the cap leaves, so a parent with a million children is never
            # read whole. Rows count edges (a child reached twice, or already seen, is a row more), so the cap is held to the
            # new nodes and the statement gets room for repeats; a statement cut at its limit answers incomplete (only ever early).
            left = None if cap is None else cap + 1 - len(reached) - len(new)
            if left is not None and left <= 0:
                raise ReachOverflow
            limit = None if left is None else 2 * left
            # LIMIT NULL reads every row.
            async with seeks(tx):
                if mode == "open":
                    rows = await tx.fetch(CHILDREN_OPEN, org, [c for c, _ in pairs], [i for _, i in pairs], _HIER_TYPES, limit)
                else:
                    rows = await tx.fetch(CHILDREN, org, [c for c, _ in pairs], [i for _, i in pairs], _HIER_TYPES, mode, granted_l, limit)
            found += [((r["from_coll"], r["from_id"]), (r["to_coll"], r["to_id"]), r["model"], r["cid"]) for r in rows]
            if cap is not None:
                new.update(c for _, c, _, _ in found[len(found) - len(rows):] if c not in seen)
                if limit is not None and len(rows) >= limit:
                    raise ReachOverflow
                over_cap(cap, len(reached) + len(new))
        frontier = []
        for p, c, model, cid in found:
            if p in seen and c not in seen:
                seen.add(c)
                reached.add(c)
                if not (model == "RECORD_GROUP_LEVEL" and cid == app_id):
                    frontier.append(c)
        over_cap(cap, len(reached))      # a bounded walk stops a hop past its cap (groups count too: it only answers sooner)
    return reached


async def _down_kept(tx: Tx, org: str, starts: list[Node], mode: str, granted_l: list[str], app_id: str, *, cap: int,
                     keep: Callable[[set[str]], Awaitable[set[str]]]) -> tuple[set[Node], set[str]]:
    """``_down`` for a bounded read: the nodes below ``starts`` that are not records (the groups and anything else the walk goes through) and the ids of the
    records ``keep`` admits (the search's filters and dates). The walk goes depth first, a statement's children at a time: the records of a statement are decided by
    ``keep`` at once, and only the admitted ones are kept and counted against ``cap``. A record the filters drop is followed (it may have children) but held only
    while its children are read, so what the walk holds is the other nodes it went through (at most ``WALK_NODE_BOUND``) and a page of ``WALK_NODE_BOUND`` child
    rows for each level of one path down, whatever ``cap`` is. A parent with more children than a page is read by keyset, so its number of children bounds nothing.
    A node the walk holds is read again when a shorter path reaches it (``seen`` holds the shallowest depth of each), and a record the filters drop is read again for each path
    that reaches it. The rows that can be such a repeat are charged against ``WALK_WORK_FACTOR`` pages, so a walk whose paths converge answers incomplete rather than read without end:
    each row of a node read again (a held node, told by ``seen``), and each row that arrives at a node with another hierarchy parent (the only way a dropped record is reached twice;
    the ``shared`` column), and each row of a dropped record with a second parent read again (``shared_dropped``; one such record is held for each, at most ``held``). Nothing is charged on a tree, whatever its size, and nothing is kept for it. The caller's own allowance (``cap``, as the unbounded read of a search with
    no kind index passes it) widens the bound on the nodes held and the rows charged, never narrows it."""
    held = max(WALK_NODE_BOUND, cap)
    work = 0
    seen: dict[Node, int] = dict.fromkeys(starts, 0)
    others: set[Node] = set()
    kept: set[str] = set()
    shared_dropped: set[Node] = set()      # the records with a second parent that the filters drop: told on arrival
    read_dropped: set[Node] = set()        # those of them whose children have been read: a later read of one is a repeat

    def count(rows: list[Any], again: frozenset[Node]) -> None:
        """Charge the rows of a read that may be a repeat: those of a parent read again, and those that arrive at a node with a second parent."""
        nonlocal work
        work += sum(1 for r in rows if r["shared"] or (r["from_coll"], r["from_id"]) in again)
        over_cap(WALK_WORK_FACTOR * held, work)

    async def pages(pairs: list[Node], again: frozenset[Node]) -> AsyncIterator[tuple[list[Any], frozenset[Node]]]:
        """The children rows of ``pairs``, at most ``WALK_NODE_BOUND`` at a time. A statement cut at a page is read again a parent at a time, each parent by keyset on its
        children, so no statement holds more than a page and a parent of any number of children is read whole. ``again``: the parents that are read again; each page comes with them and
        the dropped records with a second parent whose children were read before, told when the children are read (a parent's own, not the chunk's: what is read below an earlier
        parent comes first)."""
        async with seeks(tx):
            if mode == "open":
                rows = await tx.fetch(CHILDREN_OPEN_SHARED, org, [c for c, _ in pairs], [i for _, i in pairs], _HIER_TYPES, WALK_NODE_BOUND)
            else:
                rows = await tx.fetch(CHILDREN_SHARED, org, [c for c, _ in pairs], [i for _, i in pairs], _HIER_TYPES, mode, granted_l, WALK_NODE_BOUND)
        if len(rows) < WALK_NODE_BOUND:
            repeat = again | {p for p in pairs if p in read_dropped}
            read_dropped.update(p for p in pairs if p in shared_dropped)
            count(rows, repeat)
            yield rows, repeat
            return
        for parent in pairs:
            repeat = again | ({parent} if parent in read_dropped else frozenset())
            if parent in shared_dropped:
                read_dropped.add(parent)
            after = ("", "")
            while True:
                async with seeks(tx):
                    if mode == "open":
                        page = await tx.fetch(CHILDREN_OPEN_PAGE_SHARED, org, [parent[0]], [parent[1]], _HIER_TYPES, WALK_NODE_BOUND, *after)
                    else:
                        page = await tx.fetch(CHILDREN_PAGE_SHARED, org, [parent[0]], [parent[1]], _HIER_TYPES, mode, granted_l, WALK_NODE_BOUND, *after)
                count(page, repeat)
                if page:
                    yield page, repeat
                if len(page) < WALK_NODE_BOUND:
                    break
                after = (page[-1]["to_coll"], page[-1]["to_id"])

    async def below(parents: list[Node], depth: int, again: frozenset[Node] = frozenset()) -> None:
        if depth > MAX_HOPS:
            return
        for k in range(0, len(parents), _CHUNK):
            async for rows, repeat in pages(parents[k:k + _CHUNK], again):
                children: dict[Node, bool] = {}      # the new nodes of this page, and whether the walk goes on below each
                again_below: set[Node] = set()       # those that are read again: held before, or below a node that is read again
                shared: set[Node] = set()            # those with a second parent
                for r in rows:
                    child = (r["to_coll"], r["to_id"])
                    if seen.get(child, depth + 1) > depth and child not in children:
                        children[child] = not (r["model"] == "RECORD_GROUP_LEVEL" and r["cid"] == app_id)
                        if child in seen or (r["from_coll"], r["from_id"]) in repeat:
                            again_below.add(child)
                        if r["shared"]:
                            shared.add(child)
                decided = await keep({i for c, i in children if c == "records"}) if any(c == "records" for c, _ in children) else set()
                kept.update(decided)
                over_cap(cap, len(kept))
                for child in children:
                    if child[0] != "records":
                        others.add(child)
                        seen[child] = depth
                    elif child[1] in decided:
                        seen[child] = depth
                shared_dropped.update(c for c in shared if c[0] == "records" and c[1] not in decided and children[c])      # a dropped record: not in ``seen``, so told here
                over_cap(held, len(others) + len(shared_dropped))
                await below([c for c, follow in children.items() if follow], depth + 1, frozenset(again_below))

    await below(list(starts), 1)
    return others, kept


async def records_below_app(tx: Tx, org: str, app_id: str, granted: set[str], *, opens: bool, cap: int | None = None,
                            keep: Callable[[set[str]], Awaitable[set[str]]] | None = None) -> set[str]:
    """Ids of the records ``from_app`` would take up to ``app_id`` (so ``accessible_rows`` admits them): the walk down from the app, with the hop rule
    of an app that opens everything (``opens``) or of one that does not. A record of another connector below it is only this app's to the caller to drop.
    With ``keep`` (and ``cap``), only the records ``keep`` admits are returned and counted against ``cap`` (see ``_down_kept``)."""
    if keep is not None and cap is not None:
        return (await _down_kept(tx, org, [("apps", app_id)], "open" if opens else "app", sorted(granted), app_id, cap=cap, keep=keep))[1]
    return {i for c, i in await _down(tx, org, [("apps", app_id)], "open" if opens else "app", sorted(granted), app_id, cap=cap) if c == "records"}


async def _group_members_kept(tx: Tx, org: str, groups: list[str], cap: int, keep: Callable[[set[str]], Awaitable[set[str]]]) -> set[str]:
    """The records that belong to ``groups`` and that ``keep`` admits, read a page of ``WALK_NODE_BOUND`` ids at a time (keyset on the record id); counted against ``cap``."""
    kept: set[str] = set()
    after = ""
    while True:
        rows = await tx.fetch("""/* pipeshub:graph.access_group_members */ SELECT DISTINCT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo'
            AND e.from_coll = 'records' AND e.to_coll = 'recordGroups' AND e.to_id = ANY($2::text[]) AND e.from_id > $3 ORDER BY e.from_id LIMIT $4""",
                              org, groups, after, WALK_NODE_BOUND)
        if not rows:
            return kept
        kept |= await keep({r["from_id"] for r in rows})
        over_cap(cap, len(kept))
        if len(rows) < WALK_NODE_BOUND:
            return kept
        after = rows[-1]["from_id"]


async def reachable_records(tx: Tx, org: str, access: dict[str, Any], app_ids: list[str], *,
                            cap: int | None = None, keep: Callable[[set[str]], Awaitable[set[str]]] | None = None) -> tuple[set[str], dict[str, set[str]]]:
    """Ids of the records of the record-level apps ``app_ids`` that an arm of ``accessible_rows`` could admit, found by walking down from what the
    user reaches: the app itself, the records and groups granted to them, and the groups that declare a scope. Never more than the arms: the final decision
    stays with ``accessible_rows``; this only keeps the candidates to what the user can reach, not to everything in the app. Also, per app, the part
    that ``from_app`` itself reaches (``records_below_app``), which needs no further check. With ``cap``, raises ``ReachOverflow`` once more than
    ``cap`` nodes are reached (``record_filter_readable``). With ``keep`` as well, each record the walk reaches is decided by the search's filters and dates as
    it is read (``_down_kept``, ``_group_members_kept``), and ``cap`` counts the records admitted: what the walk holds is bounded by ``WALK_NODE_BOUND``, not by the
    answer."""
    granted = Grants(g for ids in access["by_connector"].values() for g in ids)
    bounded = cap is not None and keep is not None      # the search's filters decide each record the walk reaches (``keep``) and ``cap`` counts the admitted ones
    out: set[str] = set()
    sure: dict[str, set[str]] = {}
    for app_id in app_ids:
        gids = access["by_connector"].get(app_id) or []
        seeds: list[Node] = [(r["coll"], r["id"]) for r in await tx.fetch("""/* pipeshub:graph.access_seed_nodes */ SELECT coll, id FROM graph.nodes WHERE org_id = $1
            AND coll IN ('records', 'recordGroups') AND id = ANY($2::text[])""", org, gids)] if gids else []
        info = await _info(tx, org, seeds)
        open_seeds = [n for n in seeds if (v := info.get(n)) and v["cid"] == app_id and not v["deleted"] and v["rule"] == "OPEN"]
        declared = await _declared_groups(tx, org, app_id)
        sure[app_id] = await records_below_app(tx, org, app_id, granted, opens=False, cap=cap, keep=keep if bounded else None)
        if bounded:
            _, below_seeds = await _down_kept(tx, org, open_seeds, "seed", sorted(granted), "", cap=cap, keep=keep)       # type: ignore[arg-type]
            reached = set(sure[app_id]) | below_seeds | await keep({i for c, i in open_seeds if c == "records"})            # type: ignore[misc]
        else:
            reached_nodes = {*open_seeds, *(("records", i) for i in sure[app_id]), *await _down(tx, org, open_seeds, "seed", sorted(granted), cap=cap)}
            reached = {i for c, i in reached_nodes if c == "records"}
        if declared:     # a declared group that is granted, or that the app reaches, opens the groups below it and what belongs to them
            ok = {g for g in declared if g in granted}
            rest = [g for g in declared if g not in ok]
            if rest:
                ok |= {r["sid"] for r in await from_app(tx, org, rest, ["recordGroups"] * len(rest), [app_id] * len(rest), [False] * len(rest), granted)}
            if bounded:
                below_groups, _ = await _down_kept(tx, org, [("recordGroups", g) for g in sorted(ok)], "group", [], "", cap=cap, keep=keep)   # type: ignore[arg-type]
                groups = sorted({*ok, *(i for _, i in below_groups)})
                reached |= await _group_members_kept(tx, org, groups, cap, keep)         # type: ignore[arg-type]
            else:
                below = await _down(tx, org, [("recordGroups", g) for g in sorted(ok)], "group", [], cap=cap)
                groups = sorted({*ok, *(i for _, i in below)})
                members = await tx.fetch("""/* pipeshub:graph.access_group_members */ SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo'
                    AND e.from_coll = 'records' AND e.to_coll = 'recordGroups' AND e.to_id = ANY($2::text[]) LIMIT $3""",
                                         org, groups, None if cap is None else cap + 1)
                over_cap(cap, len(members))      # a cut list (rows, not records) answers incomplete
                reached |= {r["from_id"] for r in members}
        out |= reached
        over_cap(cap, len(out))
    return out, sure


def _is_seed(doc: dict, coll: str, app_id: str, granted: set[str], node_id: str) -> bool:
    rule = doc.get("accessRule")      # a stored null is a missing rule (OPEN), as the SQL coalesce reads it; an empty string is not OPEN
    return (coll in ("records", "recordGroups") and doc.get("connectorId") == app_id and not doc.get("isDeleted")
            and (rule is None or rule == "OPEN") and node_id in granted)


async def probe_grants(tx: Tx, org: str, probe: dict[str, Any], cross: list[str] | dict[str, Any] | None) -> dict[str, list[str]]:
    """``by_connector`` for an access whose grants are tested from the node (``probe``), as ``Neo4jProvider._kh_grants_by_probe`` tests them: a live record or group of the probe's
    connector that one of its grantees holds a permission on (an organisation's when its type shares with the organisation), and the other connectors' grants of ``cross``: a list
    of ids, or the holders to test on each node (``_kh_cross_by_probe``: ``common`` on any connector of ``probe``, ``scoped`` on its own)."""
    out = {probe["connector_id"]: (await granted_targets(tx, org, list(probe["grantees"]), list(ORG_SHARE_PERMISSION_TYPES))).get(probe["connector_id"], [])}
    if isinstance(cross, dict):
        common = await granted_targets(tx, org, list(cross.get("common") or []), list(ORG_SHARE_PERMISSION_TYPES))
        for cid in cross.get("probe") or []:
            scoped = await granted_targets(tx, org, list((cross.get("scoped") or {}).get(cid) or []), list(ORG_SHARE_PERMISSION_TYPES))
            out[cid] = [*out.get(cid, []), *common.get(cid, []), *scoped.get(cid, [])]
    elif cross:
        out[""] = list(cross)      # granted on nodes of other connectors: a grant counts on a node of any gated connector
    return out


async def vrid_rows(tx: Tx, org: str, vrids: list[str], asked: set[str]) -> list[dict[str, Any]] | None:
    """The records that carry these virtual record ids, as targets: a deleted one is left out, and a placeholder unless it is in ``asked`` (asked by node id too). None when the
    vetted read cannot answer (an id over 200 characters, or a page reaching 5000 records)."""
    uniq = list(dict.fromkeys(vrids))
    if not all(0 < len(v) <= 200 for v in uniq):      # the vetted read of graph_0004, a page of ids per call: the deleted and placeholder records are dropped here
        return None
    # The statement below (in ``accessible_rows``) cannot use the key's index under row security (`->>` is not leakproof) and reads the whole org at any size;
    # the vetted read probes the index once per id, so a batch of any size costs its ids.
    found: list[dict[str, Any]] = []
    taken: set[str] = set()
    for k in range(0, len(uniq), _VRID_IDS):
        raw = await tx.fetch(_VRID_SQL, uniq[k:k + _VRID_IDS], org)
        if len(raw) >= _VRID_PAGE:
            return None
        for r in raw:
            if r["node_id"] in taken:      # a record whose virtual record id moved between two pages (read committed) matches both
                continue
            d = _doc(r["doc"])
            if not _pgbool(d.get("isDeleted")) and (not _pgbool(d.get("isPlaceholder")) or r["node_id"] in asked):
                found.append({"coll": "records", "id": r["node_id"], "doc": d, "app_id": r["app_id"], "groups": r["groups"]})      # the doc decoded once; the id in PostgreSQL's text, as the other arms compare it
                taken.add(r["node_id"])
    return found


async def accessible_rows(tx: Tx, org: str, node_ids: list[str], vrids: list[str], access: dict[str, Any]) -> list[dict[str, Any]]:
    if access.get("probe"):      # a browse that tests grants from the node: its grants are read here, by the test Neo4j makes on the node
        access = {**access, "by_connector": await probe_grants(tx, org, access["probe"], access.get("cross"))}
    gated = set(access["gated_app_ids"])
    granted = grants_of(access)
    # two statements, each served by one index, instead of one with an OR across them (which plans badly without statistics)
    rows = await tx.fetch(_TARGETS_SQL, org, node_ids)
    if vrids:
        seen_ids = {r["id"] for r in rows}
        found = await vrid_rows(tx, org, vrids, set(node_ids))
        if found is None:      # shortcut: reads the whole org; only for an id over 200 characters or a page reaching 5000 records, split the page if those occur
            found = await tx.fetch("""/* pipeshub:graph.access_targets_vrid */ SELECT t.coll, t.id, jsonb_build_object('accessRule', t.doc->'accessRule', 'connectorId', t.doc->'connectorId', 'isDeleted', t.doc->'isDeleted', 'isPlaceholder', t.doc->'isPlaceholder', 'origin', t.doc->'origin', 'virtualRecordId', t.doc->'virtualRecordId', 'indexingStatus', t.doc->'indexingStatus', 'hasIndexedCopy', t.doc->'hasIndexedCopy', 'isInternal', t.doc->'isInternal', 'connectorName', t.doc->'connectorName', 'recordType', t.doc->'recordType') AS doc, CASE WHEN t.coll = 'apps' THEN t.id ELSE t.doc->>'connectorId' END AS app_id
            FROM graph.nodes t
            WHERE t.org_id = $1 AND t.doc->>'orgId' = $1 AND NOT coalesce((t.doc->>'isDeleted')::boolean, false)
              AND (NOT coalesce((t.doc->>'isPlaceholder')::boolean, false) OR t.id = ANY($2::text[]))
              AND t.coll = 'records' AND t.doc->>'virtualRecordId' = ANY($3::text[])""", org, node_ids, vrids)
        rows = [*rows, *(r for r in found if r["id"] not in seen_ids)]
    targets = [(r["coll"], r["id"], _doc(r["doc"]), r["app_id"]) for r in rows]
    await granted.see(tx, org, [t[1] for t in targets])
    apps = {}
    if gated:
        for a in await tx.fetch("/* pipeshub:graph.access_apps */ SELECT id, jsonb_build_object('permissionModel', doc->'permissionModel', 'type', doc->'type', 'accessLimit', doc->'accessLimit') AS doc FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = ANY($2::text[])",
                                org, sorted(gated)):
            d = _doc(a["doc"])
            apps[a["id"]] = app_opens(d)
    ok: set[str] = set()
    pending = []  # gated targets no direct arm admitted
    for coll, nid, doc, app_id in targets:
        if app_id in gated and app_id in apps:
            if coll == "apps" or _is_seed(doc, coll, app_id, granted, nid):
                ok.add(nid)
            else:
                pending.append((coll, nid, doc, app_id))
    # KB records: opened by the app, member of it
    kb = [(c, i, a) for c, i, d, a in pending if apps[a] and c == "records"]
    if kb:
        app_of_kb = {i: a for _, i, a in kb}
        # custom plan: the generic one reads every membership edge of the app (edges_by_target) instead of the asked records by key
        for r in await tx.fetch_custom_plan("/* pipeshub:graph.access_kb */ SELECT e.from_id, e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.from_coll = 'records' AND e.from_id = ANY($2::text[]) AND e.to_coll = 'apps' AND e.to_id = ANY($3::text[])",
                                org, [i for _, i, _ in kb], sorted({a for _, _, a in kb})):
            if app_of_kb[r["from_id"]] == r["to_id"]:      # a member of its own app, not of another that also opens everything
                ok.add(r["from_id"])
    pending = [p for p in pending if p[1] not in ok]
    if pending:
        # the walks below read up from these nodes level by level: what they would read is read for all of them at once (``Prefetch``), and any read it does not cover goes on as before
        tx.access_prefetch = await _prefetch(tx, org, [(p[0], p[1]) for p in pending], granted.holders() if granted.probing else None)
        tx.access_known = {} if getattr(tx, "snapshot", False) else None
        try:
            if tx.access_prefetch is not None:      # every node the walks can meet, at once
                await granted.see(tx, org, [i for _, i in tx.access_prefetch.info])
            return await _decide_pending(tx, org, pending, apps, granted, ok, targets, access)
        finally:
            tx.access_prefetch = tx.access_known = None
    return await _finish(tx, org, targets, ok, access)


async def _decide_pending(tx: Tx, org: str, pending: list[tuple[str, str, dict[str, Any], str]], apps: dict[str, bool], granted: Grants, ok: set[str],
                          targets: list[tuple[str, str, dict[str, Any], str | None]], access: dict[str, Any]) -> list[dict[str, Any]]:
    if pending:
        ids, colls, appids = [p[1] for p in pending], [p[0] for p in pending], [p[3] for p in pending]
        opens = [apps[p[3]] for p in pending]
        declared = await declared_groups(tx, org, ids, colls, appids)
        dg_by_sid: dict[str, set[str]] = {}
        for r in declared:
            dg_by_sid.setdefault(r["sid"], set()).add(r["gid"])
        app_of = {p[1]: p[3] for p in pending}
        # a declaration counts when granted or reachable from its app
        dgs = sorted({g for gs in dg_by_sid.values() for g in gs})
        await granted.see(tx, org, dgs)
        dg_ok = {g for g in dgs if g in granted}
        rest = [g for g in dgs if g not in dg_ok]
        if rest:
            a_of = {g: app_of[s] for s, gs in dg_by_sid.items() for g in gs}
            reach = await from_app(tx, org, rest, ["recordGroups"] * len(rest), [a_of[g] for g in rest], [apps[a_of[g]] for g in rest], granted)
            dg_ok |= {r["sid"] for r in reach}
        declared_ok = {s for s, gs in dg_by_sid.items() if gs & dg_ok}
        ok |= declared_ok
        left = [(i, c, a, o) for i, c, a, o in zip(ids, colls, appids, opens, strict=True) if i not in ok]
        if left:
            reach = await from_app(tx, org, [x[0] for x in left], [x[1] for x in left], [x[2] for x in left], [x[3] for x in left], granted)
            ok |= {r["sid"] for r in reach}
        left = [x for x in left if x[0] not in ok]
        if left and (granted or granted.probing):
            pairs = await below_seed(tx, org, [x[0] for x in left], [x[1] for x in left], [x[2] for x in left], granted)
            seeds = sorted({r["seed"] for r in pairs})
            if seeds:
                seed_app = {r["seed"]: app_of[r["sid"]] for r in pairs}
                # a seed another arm admits is not a seed: its hierarchy-only children stay out
                seed_coll = {r["seed"]: r["seed_coll"] for r in pairs}
                bad = {r["sid"] for r in await from_app(tx, org, seeds, [seed_coll[s] for s in seeds],
                                                       [seed_app[s] for s in seeds], [apps[seed_app[s]] for s in seeds], granted)}
                dd = await declared_groups(tx, org, seeds, [seed_coll[s] for s in seeds], [seed_app[s] for s in seeds])
                dgs2 = sorted({r["gid"] for r in dd})
                await granted.see(tx, org, dgs2)
                dg2_ok = {g for g in dgs2 if g in granted}
                rest2 = [g for g in dgs2 if g not in dg2_ok]
                if rest2:
                    a2 = {r["gid"]: seed_app[r["sid"]] for r in dd}
                    dg2_ok |= {r["sid"] for r in await from_app(tx, org, rest2, ["recordGroups"] * len(rest2), [a2[g] for g in rest2],
                                                                 [apps[a2[g]] for g in rest2], granted)}
                bad |= {r["sid"] for r in dd if r["gid"] in dg2_ok}
                good = {(r["sid"]) for r in pairs if r["seed"] not in bad}
                ok |= good
    return await _finish(tx, org, targets, ok, access)


async def _finish(tx: Tx, org: str, targets: list[tuple[str, str, dict[str, Any], str | None]], ok: set[str], access: dict[str, Any]) -> list[dict[str, Any]]:
    # a record outside every app (a chat attachment): only a grant on the record itself opens it
    orphan = [(c, i, d) for c, i, d, a in targets if i not in ok and c == "records" and d.get("origin") not in (None, "CONNECTOR")]
    outside: set[str] = set()
    if orphan and access["grantee_ids"]:
        known = {r["id"] for r in await tx.fetch("/* pipeshub:graph.access_orphan_apps */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = ANY($2::text[])",
                                                 org, sorted({d.get("connectorId") for _, _, d in orphan if d.get("connectorId")}))}
        cand = [i for c, i, d in orphan if d.get("connectorId") not in known]
        if cand:
            for r in await tx.fetch("""/* pipeshub:graph.access_orphan */ SELECT DISTINCT e.to_id FROM graph.edges e
                WHERE e.org_id = $1 AND e.coll = 'permission' AND e.to_coll = 'records' AND e.to_id = ANY($2::text[]) AND e.from_id = ANY($3::text[])
                  AND e.from_coll = ANY($5::text[])      -- the grantees' collections: a SourceAccount sharing a grantee's id holds nothing
                  AND (e.from_coll <> 'organizations' OR e.doc->>'type' = ANY($4::text[]))""", org, cand, access["grantee_ids"], list(ORG_SHARE_PERMISSION_TYPES), PRINCIPALS):
                ok.add(r["to_id"])
                outside.add(r["to_id"])
    chat_files = {i for _, i, d in orphan if i in outside and (d.get("connectorName") == "ATTACHMENTS" or d.get("recordType") == "ARTIFACT")}
    return [{**row, "chatFile": row["id"] in chat_files} for row in await shape(tx, org, targets, ok)]


async def admitted_rows(tx: Tx, org: str, ids: list[str]) -> list[dict[str, Any]]:
    """The rows ``accessible_rows`` returns for ids that something else (the typed graph) has already admitted: read by the same statement, so a node the walk would not even look at
    (another org's document, a deleted one) is dropped here too, and shaped the same way."""
    rows = await tx.fetch(_ADMITTED_SQL, org, ids)
    targets = [(r["coll"], r["id"], _doc(r["doc"]), r["app_id"]) for r in rows]
    return await shape(tx, org, targets, {t[1] for t in targets}, {(r["coll"], r["id"]): r["groups"] for r in rows})


async def shape(tx: Tx, org: str, targets: list[tuple[str, str, dict[str, Any], str | None]], ok: set[str],
                read: Mapping[Node, list[str]] | None = None) -> list[dict[str, Any]]:
    """The rows of the admitted targets. ``read``: the record groups of targets whose statement read them already. ``chatFile`` is false here: only a record outside every App can be a
    chat's file, and ``_finish`` marks those."""
    out = []
    groups: dict[tuple[str, str], list[str]] = {k: list(g) for k, g in (read or {}).items()}
    admitted = [(c, i) for c, i, d, a in targets if i in ok and (c, i) not in groups]
    if admitted:
        for r in await tx.fetch("/* pipeshub:graph.access_groups */ SELECT e.from_coll, e.from_id, array_agg(e.to_id) AS g FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.to_coll = 'recordGroups' AND e.from_id = ANY($2::text[]) GROUP BY e.from_coll, e.from_id",
                                org, [i for _, i in admitted]):
            groups[(r["from_coll"], r["from_id"])] = list(r["g"])
    for c, i, d, _a in targets:
        if i in ok:
            out.append({"id": i, "vrid": d.get("virtualRecordId"), "connectorId": d.get("connectorId"), "indexingStatus": d.get("indexingStatus"),
                        "hasIndexedCopy": bool(d.get("hasIndexedCopy")), "isInternal": bool(d.get("isInternal")), "isPlaceholder": bool(d.get("isPlaceholder")), "groupIds": groups.get((c, i), []), "chatFile": False})
    return out
