"""What else a change to a node changes in kg: the hierarchy parents whose last child came or went (their ``leaf`` flag, and their grants'), found from the graph as it is now
and from the rows kg held before, and which nodes kg already holds a row for."""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.services.graph_db.postgres.kg.model import (
    CODE_COLL,
    CODE_EPOCH,
    COLL_CODE,
    HIERARCHY,
    RECORD_COLLS,
    Key,
)
from app.services.graph_db.postgres.kg.reader import load_sks, seeks

if TYPE_CHECKING:
    from app.core.db import Tx


def _pairs(keys: set[Key]) -> tuple[list[str], list[str]]:
    """The collections and ids of ``keys`` as two parallel arrays, sorted: an edge end is matched on both, never on the id alone (a record and a record group can share one)."""
    ks = sorted(keys)
    return [k[0] for k in ks], [k[1] for k in ks]


async def held_flags(tx: Tx, org: str, keys: set[Key]) -> dict[Key, bool | None]:
    """The keys among ``keys`` that kg holds a record row for (one read of the unique key (coll, id) per 5,000), each with the row's ``granted``: None when its connector's copy is
    not verified, since the stamps of such a copy were compiled from the graph (stampgraph) and the flag does not say what they saw."""
    ks = sorted((COLL_CODE[k[0]], k[1]) for k in keys if k[0] in COLL_CODE)
    out: dict[Key, bool | None] = {}
    for i in range(0, len(ks), 5000):
        part = ks[i:i + 5000]
        rows = await tx.fetch("""/* pipeshub:kg.held */ SELECT r.coll, r.id, CASE WHEN s.app_sk IS NOT NULL THEN r.granted END AS granted FROM kg.records r
            JOIN unnest($2::smallint[], $3::text[]) AS k(c, i) ON r.coll = k.c AND r.id = k.i
            LEFT JOIN kg.projection_state s ON s.org_id = r.org_id AND s.app_sk = r.app_sk AND s.mode IN ('shadow', 'enforce') AND s.code_epoch = $4
            WHERE r.org_id = $1""", org, [c for c, _ in part], [x for _, x in part], CODE_EPOCH)
        out |= {(CODE_COLL[r["coll"]], r["id"]): r["granted"] for r in rows}
    return out


async def held_keys(tx: Tx, org: str, keys: set[Key]) -> set[Key]:
    """The keys among ``keys`` that kg holds a record row for."""
    return set(await held_flags(tx, org, keys))


async def _keys_of(tx: Tx, org: str, sks: set[int]) -> set[Key]:
    if not sks:
        return set()
    rows = await tx.fetch("/* pipeshub:kg.keys_of */ SELECT coll, id FROM kg.node_keys WHERE org_id = $1 AND sk = ANY($2::bigint[])", org, sorted(sks))
    return {(CODE_COLL[r["coll"]], r["id"]) for r in rows}


async def _kg_parents(tx: Tx, org: str, keys: set[Key]) -> set[Key]:
    """The parents and groups of ``keys`` in the rows kg held, which can still name an edge the graph has since lost (an index lookup on the sks of the keys)."""
    sks = sorted((await load_sks(tx, org, {k for k in keys if k[0] in COLL_CODE})).values())
    if not sks:
        return set()
    found: set[int] = set()
    found |= {r["x"] for r in await tx.fetch("/* pipeshub:kg.ups_parent */ SELECT parent_sk AS x FROM kg.records WHERE org_id = $1 AND sk = ANY($2::bigint[]) AND parent_sk IS NOT NULL", org, sks)}
    found |= {r["x"] for r in await tx.fetch("/* pipeshub:kg.ups_group */ SELECT group_sk AS x FROM kg.records WHERE org_id = $1 AND sk = ANY($2::bigint[]) AND group_sk IS NOT NULL", org, sks)}
    found |= {r["x"] for r in await tx.fetch("/* pipeshub:kg.ups_links */ SELECT parent_sk AS x FROM kg.links WHERE org_id = $1 AND child_sk = ANY($2::bigint[])", org, sks)}
    return await _keys_of(tx, org, found)


# The hierarchy parents of the nodes ($2, $5), one seek of edges_by_target per node under reader.seeks (as graph_children reads the other way): joined to the list of nodes, the
# planner reads every relation of the org once the list is a page long.
GRAPH_UPS = """/* pipeshub:kg.graph_ups */ SELECT k.c AS ccoll, k.i AS child, e.from_coll, e.from_id FROM unnest($2::text[], $5::text[]) AS k(c, i) CROSS JOIN LATERAL (
        SELECT e.from_coll, e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.to_id >= k.i AND e.to_id <= k.i AND e.to_coll = k.c
          AND e.doc->>'relationshipType' = ANY($3::text[]) AND e.from_coll = ANY($4::text[]) ORDER BY e.to_id OFFSET 0) e"""


async def _graph_parents(tx: Tx, org: str, keys: set[Key]) -> list[tuple[Key, Key]]:
    """(node, a hierarchy parent of it in the graph, whether or not the parent exists as a node)."""
    colls, ids = _pairs(keys)
    async with seeks(tx):
        rows = await tx.fetch(GRAPH_UPS, org, colls, list(HIERARCHY), list(RECORD_COLLS), ids)
    return [((r["ccoll"], r["child"]), (r["from_coll"], r["from_id"])) for r in rows]


async def existing(tx: Tx, org: str, keys: set[Key]) -> set[Key]:
    """The keys among ``keys`` that are nodes of the graph."""
    if not keys:
        return set()
    colls, ids = _pairs(keys)
    rows = await tx.fetch("""/* pipeshub:kg.existing */ SELECT n.coll, n.id FROM graph.nodes n JOIN unnest($2::text[], $3::text[]) AS k(c, i) ON n.coll = k.c AND n.id = k.i
        WHERE n.org_id = $1""", org, colls, ids)
    return {(r["coll"], r["id"]) for r in rows}


async def parents_of(tx: Tx, org: str, keys: set[Key]) -> set[Key]:
    """The hierarchy parents of ``keys`` now and in the rows kg held before: a node whose last child went (or came) changes its ``leaf`` and its grants' ``leaf``."""
    recs = {k for k in keys if k[0] in RECORD_COLLS}
    if not recs:
        return set()
    return {k for k in {p for _, p in await _graph_parents(tx, org, recs)} | await _kg_parents(tx, org, recs) if k[0] in RECORD_COLLS} - recs


async def moved_parents(tx: Tx, org: str, keys: set[Key]) -> set[Key]:
    """The record-like hierarchy parents that re-deriving ``keys`` adds or drops: for each key, the parents the graph holds now (existing nodes) against the parents kg holds
    (``parent_sk`` and the hierarchy links). Read under the lock, so kg's rows are the ones the write replaces. A node that is projected only because one of its children changed
    has its row rewritten, and a parent that row stops naming has lost a child nothing else names, one it starts naming has gained one: either is re-flagged in the same unit."""
    recs = {k for k in keys if k[0] in RECORD_COLLS}
    if not recs:
        return set()
    now: dict[Key, set[Key]] = {}
    ups = await _graph_parents(tx, org, recs)
    there = await existing(tx, org, {p for _, p in ups})
    for child, parent in ups:
        if parent in there:
            now.setdefault(child, set()).add(parent)
    before: dict[Key, set[Key]] = {}
    sks = sorted((await load_sks(tx, org, recs)).values())
    for r in await tx.fetch("""/* pipeshub:kg.parent_before */ SELECT c.coll AS ccoll, c.id AS child, p.coll AS pcoll, p.id AS pid FROM kg.records r JOIN kg.node_keys c ON c.org_id = r.org_id AND c.sk = r.sk
            JOIN kg.node_keys p ON p.org_id = r.org_id AND p.sk = r.parent_sk WHERE r.org_id = $1 AND r.sk = ANY($2::bigint[])
            UNION SELECT c.coll, c.id, p.coll, p.id FROM kg.links l JOIN kg.node_keys c ON c.org_id = l.org_id AND c.sk = l.child_sk JOIN kg.node_keys p ON p.org_id = l.org_id AND p.sk = l.parent_sk
            WHERE l.org_id = $1 AND l.child_sk = ANY($2::bigint[]) AND l.kind = 1""", org, sks):
        before.setdefault((CODE_COLL[r["ccoll"]], r["child"]), set()).add((CODE_COLL[r["pcoll"]], r["pid"]))
    out: set[Key] = set()
    for k in recs:
        out |= now.get(k, set()) ^ before.get(k, set())
    return {k for k in out if k[0] in RECORD_COLLS} - recs


# The children and members of the nodes $2 (sks) in the rows kg holds (a row naming the node as its parent or group, and its links), each a seek of its own index by the node as a
# range of one value (records_parent, records_group, links_pkey), and the child's key by node_keys' unique sk: a plan of those indexes whatever the statistics, under reader.seeks.
KIDS_KG = """/* pipeshub:kg.kids_kg */ SELECT n.coll, n.id FROM unnest($2::bigint[]) AS p(sk) CROSS JOIN LATERAL (
      (SELECT r.sk AS x FROM kg.records r WHERE r.org_id = $1 AND r.parent_sk >= p.sk AND r.parent_sk <= p.sk ORDER BY r.parent_sk, r.sk)
      UNION ALL (SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.group_sk >= p.sk AND r.group_sk <= p.sk ORDER BY r.group_sk, r.sk)
      UNION ALL (SELECT l.child_sk FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk >= p.sk AND l.parent_sk <= p.sk ORDER BY l.parent_sk, l.kind, l.child_sk)) c
    CROSS JOIN LATERAL (SELECT * FROM (SELECT k.sk, k.coll, k.id FROM kg.node_keys k WHERE k.org_id = $1 AND k.sk >= c.x ORDER BY k.sk LIMIT 1) s WHERE s.sk = c.x OFFSET 0) n
    LIMIT $3"""


async def children_of(tx: Tx, org: str, keys: set[Key]) -> set[Key]:
    """The hierarchy children and group members of ``keys`` now (the graph) and in the rows kg held before (which can still name an edge the graph has since lost)."""
    return (await children_capped(tx, org, keys, None))[0]


async def children_capped(tx: Tx, org: str, keys: set[Key], limit: int | None) -> tuple[set[Key], bool]:
    """:func:`children_of` with each of its three reads stopped after ``limit`` rows, so that a caller that only needs to know whether there are more than that does not read a large
    group's members whole; and whether a read stopped there (some children may be missing)."""
    recs = {k for k in keys if k[0] in RECORD_COLLS}
    if not recs:
        return set(), False
    sks = sorted((await load_sks(tx, org, recs)).values())
    now, cut = await graph_children(tx, org, recs, limit)
    bound = None if limit is None else 3 * limit      # kg's rows name a child once by its parent, once by its group and once by a link
    async with seeks(tx):
        held = await tx.fetch(KIDS_KG, org, sks, bound) if sks else []
    return {k for k in now | {(CODE_COLL[r["coll"]], r["id"]) for r in held} if k[0] in RECORD_COLLS}, cut or (bound is not None and len(held) >= bound)


async def graph_children(tx: Tx, org: str, recs: set[Key], limit: int | None = None) -> tuple[set[Key], bool]:
    """The hierarchy children and group members of the record-like keys ``recs`` in the graph as it is now, each read stopped after ``limit`` rows; and whether one stopped there."""
    colls, ids = _pairs(recs)
    # One seek per key on its own edges, under reader.seeks and in its index's order (OFFSET 0 keeps each lateral a loop): as a join, the planner reads the org's whole relations
    # once a key list is long, which a whole-connector restamp page always is. The children by parent in byte order (edges_by_neighbour_out), the members by target with the target
    # as a range of one value (edges_by_target), as hierarchy.py spells a key.
    async with seeks(tx):
        kids = await tx.fetch("""/* pipeshub:kg.graph_kids */ SELECT e.to_coll, e.to_id FROM unnest($2::text[], $5::text[]) AS k(c, i) CROSS JOIN LATERAL (
            SELECT e.to_coll, e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.from_coll = k.c AND e.from_id COLLATE "C" = k.i COLLATE "C"
            AND e.doc->>'relationshipType' = ANY($3::text[]) AND e.to_coll = ANY($4::text[])
            ORDER BY e.from_coll, e.from_id COLLATE "C", e.to_coll COLLATE "C", e.to_id COLLATE "C" OFFSET 0) e LIMIT $6""", org, colls, list(HIERARCHY), list(RECORD_COLLS), ids, limit)
        members = await tx.fetch("""/* pipeshub:kg.graph_members */ SELECT e.from_coll, e.from_id FROM unnest($2::text[], $4::text[]) AS k(c, i) CROSS JOIN LATERAL (
            SELECT e.from_coll, e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.to_id >= k.i AND e.to_id <= k.i AND e.to_coll = k.c
            AND e.from_coll = ANY($3::text[]) ORDER BY e.to_id OFFSET 0) e LIMIT $5""", org, colls, list(RECORD_COLLS), ids, limit)
    return {(r[0], r[1]) for r in (*kids, *members)}, limit is not None and max(len(kids), len(members)) >= limit


async def held_apps(tx: Tx, org: str, keys: set[Key]) -> dict[Key, str | None]:
    """The connector kg holds each of ``keys`` under (None: a row with no connector); a key kg holds no row for is not in the result."""
    ks = sorted((COLL_CODE[k[0]], k[1]) for k in keys if k[0] in COLL_CODE)
    out: dict[Key, str | None] = {}
    for i in range(0, len(ks), 5000):
        part = ks[i:i + 5000]
        rows = await tx.fetch("""/* pipeshub:kg.held_apps */ SELECT r.coll, r.id, a.id AS app FROM kg.records r JOIN unnest($2::smallint[], $3::text[]) AS k(c, i) ON r.coll = k.c AND r.id = k.i
            LEFT JOIN kg.node_keys a ON a.org_id = r.org_id AND a.sk = r.app_sk WHERE r.org_id = $1""", org, [c for c, _ in part], [x for _, x in part])
        out |= {(CODE_COLL[r["coll"]], r["id"]): r["app"] for r in rows}
    return out
