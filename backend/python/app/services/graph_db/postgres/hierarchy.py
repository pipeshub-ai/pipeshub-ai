"""Record groups, the record hierarchy and the delete of a record's subtree.

A record's hierarchy edges are ``nodeRelations`` rows (``PARENT_CHILD``, ``ATTACHMENT``) with no key; the groups a record belongs to are ``belongsTo``
edges. A walk is a recursive CTE that deduplicates by node, so a cycle ends. A subtree delete walks a level at a time with array lookups and removes
the whole set in one transaction. Every method resolves the ambient org before its ``try``; every statement is a literal with bound parameters.
"""
from __future__ import annotations

import functools
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import EDGE_COLLECTION_TO_RELATIONSHIP
from app.core.org_context import current_org_id
from app.models.entities import RecordGroup
from app.services.graph_db.common.name_match import name_query_key
from app.services.graph_db.common.utils import (
    CANONICAL_PARENT_RELATION_TYPES,
    PATH_MAX_CANDIDATES,
    counted_in_stats,
    deleted_record_taxonomy_refs,
    select_canonical_chain_names,
)
from app.services.graph_db.copy_fence import CopyFenceError
from app.services.graph_db.postgres.base import (
    PgBase,
    _arango,
    _check_type_edge,
    _doc,
    _edge,
    _edge_scope,
    _ekey,
    _j,
    _target_columns,
)
from app.services.graph_db.postgres.kg import hierarchy as kg_hier
from app.services.graph_db.postgres.kg.reader import seeks
from app.services.graph_db.postgres.link_keys import _hard_delete_marks
from app.services.graph_db.postgres.records import _TYPE_COLLS
from app.services.graph_db.taxonomy import RECORD_ENRICHMENT_EDGE_COLLECTIONS
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.core.db import Tx
    from app.services.graph_db.copy_fence import CopyFence

_ORG_FIELD = "orgId"  # the org property of a graph document
_EDGE_COLLS = sorted({*EDGE_COLLECTION_TO_RELATIONSHIP, CollectionNames.RECORD_LINKS.value, CollectionNames.INTER_CATEGORY_RELATIONS.value})
_NODE_COLLS = ["records", "blocks", *_TYPE_COLLS]


def _removed(record: dict) -> dict:
    return {"record_id": record["id"], "name": record.get("recordName", "Unknown"), "counted": counted_in_stats(record)}


async def _remove_records(tx: Tx, org: str, ids: list[str], *, find_blocks: bool = True) -> int:
    """Remove records with their type documents, blocks and every edge touching any of them; returns the records removed. ``find_blocks`` False leaves the blocks
    to the caller: finding them reads every block of the org."""
    if not ids:
        return 0
    # The records are locked before anything attached to them is read: a writer that is adding a block or a type document holds its record's row until it
    # commits, so the reads below (statements of their own, with fresh snapshots) see what it wrote instead of leaving it without an owner.
    await tx.execute("""/* pipeshub:graph.records_remove_lock_records */ SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[])
        ORDER BY id FOR UPDATE""", org, ids)
    # A token on each key the records live at, and their link state and key edges gone, in this unit.
    await _hard_delete_marks(tx, org, ids)
    # custom plan: a generic one compares every block with every id in turn, one after the other
    extra = [r["id"] for r in await tx.fetch_custom_plan("""/* pipeshub:graph.records_remove_blocks */ SELECT id FROM graph.nodes
        WHERE org_id = $1 AND coll = 'blocks' AND doc->>'recordId' = ANY($2::text[])""", org, ids)] if find_blocks else []
    linked = [r["to_id"] for r in await tx.fetch("""/* pipeshub:graph.records_remove_types */ SELECT e.to_id FROM graph.edges e
        WHERE e.org_id = $1 AND e.coll = 'isOfType' AND e.from_id = ANY($2::text[]) AND e.to_coll = ANY($3::text[])""", org, ids, _TYPE_COLLS)]
    everything = sorted({*ids, *extra, *linked})
    # Every row the deletes touch is locked first, nodes then edges, each in key order, so two overlapping deletes wait for each other
    # instead of deadlocking (a delete statement takes its row locks in plan order).
    await tx.execute("""/* pipeshub:graph.records_remove_lock_nodes */ SELECT 1 FROM graph.nodes WHERE org_id = $1
        AND ((coll = 'records' AND id = ANY($2::text[])) OR (coll = ANY($3::text[]) AND id = ANY($4::text[])) OR (coll = 'blocks' AND id = ANY($5::text[])))
        ORDER BY coll, id FOR UPDATE""", org, ids, _TYPE_COLLS, everything, extra)
    await tx.execute("""/* pipeshub:graph.records_remove_lock_edges */ SELECT 1 FROM graph.edges WHERE org_id = $1 AND coll = ANY($2::text[])
        AND ((from_id = ANY($3::text[]) AND from_coll = ANY($4::text[])) OR (to_id = ANY($3::text[]) AND to_coll = ANY($4::text[])))
        ORDER BY coll, from_coll, from_id, to_coll, to_id, ekey FOR UPDATE""", org, _EDGE_COLLS, everything, _NODE_COLLS)
    await tx.execute("""/* pipeshub:graph.records_remove_edges_from */ DELETE FROM graph.edges
        WHERE org_id = $1 AND coll = ANY($2::text[]) AND from_id = ANY($3::text[]) AND from_coll = ANY($4::text[])""", org, _EDGE_COLLS, everything, _NODE_COLLS)
    await tx.execute("""/* pipeshub:graph.records_remove_edges_to */ DELETE FROM graph.edges
        WHERE org_id = $1 AND coll = ANY($2::text[]) AND to_id = ANY($3::text[]) AND to_coll = ANY($4::text[])""", org, _EDGE_COLLS, everything, _NODE_COLLS)
    return await tx.fetchval("""/* pipeshub:graph.records_remove_nodes */ WITH d AS (DELETE FROM graph.nodes WHERE org_id = $1 AND
        ((coll = 'records' AND id = ANY($2::text[])) OR (coll = ANY($3::text[]) AND id = ANY($4::text[])) OR (coll = 'blocks' AND id = ANY($5::text[])))
        RETURNING coll) SELECT count(*) FILTER (WHERE coll = 'records') FROM d""", org, ids, _TYPE_COLLS, everything, extra)


# Whether each collection has a live child: one is enough, so the outer LIMIT 1 stops at the first, where a DISTINCT over the join read every child of every
# collection. Each child is read by its key: joined, a planner without statistics scanned the org's records once per collection. The collection comes from ``c``
# (OFFSET 0 keeps it a subquery), as in get_connector_stats: a literal 'records' lets a partial records index bounded by the org alone look as cheap. A
# collection's edges are a range of one value in edges_by_target's order (org, coll, to_id), read under kg.reader.seeks (no sort, bitmap or sequential scan):
# only that index returns them so. On a leaf whose statistics put the org at a row, ``to_id = k.id`` tied with the primary key (org, coll, from_id, ...), where
# to_id is not leading: PostgreSQL 17 read every belongsTo edge of the org per collection, and PostgreSQL 18 skip-scanned it, sorted, from the primary key.
HUB_ROOT_KB_CHILDREN = """/* pipeshub:graph.hub_root_kb_children */ SELECT k.id FROM unnest($2::text[]) k(id)
    CROSS JOIN (SELECT 'records'::text AS rec OFFSET 0) c CROSS JOIN LATERAL (
    SELECT 1 FROM (SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.to_id >= k.id AND e.to_id <= k.id
      AND e.from_coll = 'records' AND e.to_coll = 'apps' ORDER BY e.to_id OFFSET 0) e
    CROSS JOIN LATERAL (SELECT n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = c.rec AND n.id = e.from_id LIMIT 1) r
    WHERE r.doc->>'connectorId' = k.id AND r.doc->>'orgId' = $1 AND r.doc->>'isDeleted' IS DISTINCT FROM 'true' AND r.doc->>'isPlaceholder' IS DISTINCT FROM 'true'
    LIMIT 1) x"""

# Upwards from the asked ids, on graph.* alone (this is the reference kg's sample is held to): each node's hierarchy parents (records, by PARENT_CHILD or
# ATTACHMENT) a level at a time, as far as the deepest level asked, and the first one that is a member of the parent. Read downwards from the parent's members,
# a group's every record was read to answer for a page of them. Each read is a lateral subquery of its own (OFFSET 0, LIMIT 1): flattened into a join, with no
# statistics for the organisation yet, the planner read every relation of the org and every member of the group to hash them. A node's parents are a range of
# edges_by_target in its order (as kg.trash reads a record's parent), a node's membership a range of the primary key in its order, a group by its key in its order,
# all with sorts off (DEPTHS_SORTS_OFF): left to the planner, with or without statistics, they took edges_by_neighbour_out bounded by the org only, the group's members
# by edges_by_target, and the org's groups by connector. ``to_id || ''`` keeps the parent's id out of the index choice too.
# Under these settings only the index whose order a statement asks for can answer it: each read above asks for its key's order.
DEPTHS_SORTS_OFF = """/* pipeshub:graph.depths_sorts_off */ WITH s AS MATERIALIZED (SELECT current_setting('enable_sort') AS was) SELECT was, set_config('enable_sort', 'off', true) FROM s"""
DEPTHS_SORTS_BACK = "/* pipeshub:graph.depths_sorts_back */ SELECT set_config('enable_sort', $1, true)"
DEPTHS_APP = """/* pipeshub:graph.get_node_depths_batch_app */ WITH RECURSIVE up(node, cur, k) AS (SELECT q.id, q.id, 0 FROM unnest($3::text[]) AS q(id)
                  UNION SELECT up.node, e.from_id, up.k + 1 FROM up JOIN LATERAL (SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations'
                      AND e.to_id >= up.cur AND e.to_id <= up.cur AND e.to_coll = 'records' AND e.from_coll = 'records' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')
                      ORDER BY e.to_id OFFSET 0) e ON true
                  WHERE up.k < $4)
                    SELECT up.node AS id, min(up.k) + 1 AS lvl FROM up CROSS JOIN LATERAL (SELECT 1 FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'belongsTo'
                        AND b.from_id >= up.cur AND b.from_id <= up.cur AND b.from_coll = 'records' AND (b.to_coll = 'apps' AND b.to_id || '' = $2 OR b.to_coll = 'recordGroups' AND EXISTS (SELECT 1 FROM graph.nodes g
                          WHERE g.org_id = $1 AND g.coll = 'recordGroups' AND g.id >= b.to_id AND g.id <= b.to_id AND (g.doc->>'connectorId') || '' = $2
                            AND NOT coalesce((g.doc->>'isDeleted')::boolean, false) ORDER BY g.id OFFSET 0))
                        ORDER BY b.from_id LIMIT 1) m
                    GROUP BY up.node"""
DEPTHS_GROUP = """/* pipeshub:graph.get_node_depths_batch_group */ WITH RECURSIVE up(node, cur, k) AS (SELECT q.id, q.id, 0 FROM unnest($3::text[]) AS q(id)
                  UNION SELECT up.node, e.from_id, up.k + 1 FROM up JOIN LATERAL (SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations'
                      AND e.to_id >= up.cur AND e.to_id <= up.cur AND e.to_coll = 'records' AND e.from_coll = 'records' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')
                      ORDER BY e.to_id OFFSET 0) e ON true
                  WHERE up.k < $4)
                    SELECT up.node AS id, min(up.k) + 1 AS lvl FROM up CROSS JOIN LATERAL (SELECT 1 FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'belongsTo'
                        AND b.from_id >= up.cur AND b.from_id <= up.cur AND b.from_coll = 'records' AND b.to_coll = 'recordGroups' AND b.to_id || '' = $2 ORDER BY b.from_id LIMIT 1) m
                    GROUP BY up.node"""
DEPTHS_RECORD = """/* pipeshub:graph.get_node_depths_batch_record */ WITH RECURSIVE up(node, cur, k) AS (SELECT q.id, q.id, 0 FROM unnest($3::text[]) AS q(id)
                  UNION SELECT up.node, e.from_id, up.k + 1 FROM up JOIN LATERAL (SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations'
                      AND e.to_id >= up.cur AND e.to_id <= up.cur AND e.to_coll = 'records' AND e.from_coll = 'records' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')
                      ORDER BY e.to_id OFFSET 0) e ON true
                  WHERE up.k < $4)
                    SELECT up.node AS id, min(up.k) AS lvl FROM up WHERE up.cur = $2 AND up.k >= 1 GROUP BY up.node"""


class HierarchyMixin(PgBase):
    async def _rows(self, sql: str, *args: Any, transaction: str | None = None) -> list:  # noqa: ANN401
        return await self._q(lambda tx: tx.fetch(sql, *args), transaction)

    async def create_edges_if_absent(
        self, edges: list[dict], collection: str, transaction: str | None = None, *, count_created: bool = False,
        lock_grants: Sequence[tuple[str, str, str, str]] = (), lock_held: set[str] | None = None,      # ignored: see the interface
    ) -> None:
        """Create the edges that are not there (both ends must exist); an existing edge keeps its properties."""
        if count_created:  # this store does not report which edges a write created; the store's before/after comparison covers it
            raise NotImplementedError("create_edges_if_absent(count_created=True) is not supported on the PostgreSQL graph store")
        if not edges:
            return
        org = current_org_id()
        rows: dict[tuple, dict] = {}
        for e in edges:
            fc, fi, tc, ti, props = _edge(e)
            _check_type_edge(collection, fc)
            self._validator.validate_edge(collection, props)
            key = _ekey(collection, props)
            rows.setdefault((fc, fi, tc, ti, key), {"fc": fc, "fi": fi, "tc": tc, "ti": ti, "k": key, "doc": props})      # the first of a duplicate wins, as MERGE ... ON CREATE
        # as batch_create_edges: the app locks of lock_grants are taken before the first row is written
        await self._q(lambda tx: tx.execute("""/* pipeshub:graph.create_edges_if_absent */ WITH lt AS (SELECT t.coll, t.doc->>'connectorId' AS app FROM graph.nodes t WHERE t.org_id = $1 AND t.coll = ANY($4::text[]) AND t.id = ANY($5::text[])
                     AND cardinality($5::text[]) > 0      -- the arrays an index takes, then the exact pairs
                     AND EXISTS (SELECT 1 FROM unnest($4::text[], $5::text[]) AS q(c, i) WHERE q.c = t.coll AND q.i = t.id)),
                  -- the locks of the grants' targets (common.grant_locks), in one order: the org's, exclusively, for a team or a node without a connector,
                  -- then each app's, shared
                  held AS (SELECT (SELECT count(pg_advisory_xact_lock(hashtextextended('grant_org:' || $1, 0)))
                                     FROM (SELECT 1 FROM lt WHERE lt.coll = 'teams' OR lt.app IS NULL LIMIT 1) o)
                                + (SELECT count(pg_advisory_xact_lock_shared(hashtextextended('grant_app:' || $1 || ':' || s.a, 0)))
                                     FROM (SELECT DISTINCT lt.app AS a FROM lt WHERE lt.app IS NOT NULL AND lt.coll <> 'teams' ORDER BY 1) s) AS n)
            INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT $1, $2, x.fc, x.fi, x.tc, x.ti, x.k, jsonb_strip_nulls(x.doc)
            FROM jsonb_to_recordset($3::jsonb) AS x(fc text, fi text, tc text, ti text, k text, doc jsonb)
            WHERE (SELECT n FROM held) >= 0
              AND EXISTS (SELECT 1 FROM graph.nodes f WHERE f.org_id = $1 AND f.coll = x.fc AND f.id = x.fi)
              AND EXISTS (SELECT 1 FROM graph.nodes t WHERE t.org_id = $1 AND t.coll = x.tc AND t.id = x.ti)
            ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO NOTHING""", org, collection, _j(list(rows.values())),
                                            *_target_columns(lock_grants)), transaction, write=True)

    async def copy_document_relationships(
        self, source_key: str, target_key: str, transaction: str | None = None, *, fence: CopyFence | None = None
    ) -> bool:
        """Copy a record's taxonomy edges (departments, categories, languages, topics) to another record; an edge the target has stays.

        With ``fence`` both records are read ``FOR SHARE`` in the same transaction as the copy, so neither can move to another revision until the
        edges are written; a record on another revision writes nothing and returns False."""
        org = current_org_id()
        try:
            colls = [c for c in RECORD_ENRICHMENT_EDGE_COLLECTIONS if c != CollectionNames.MENTIONS_ENTITY.value]

            async def go(tx: Tx) -> bool:
                if fence is None:
                    if not await tx.fetchval("/* pipeshub:graph.copy_document_relationships_target */ SELECT EXISTS (SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = $2)", org, target_key):
                        return False        # as the Neo4j provider, which matches both ends: a missing target gets nothing
                else:
                    held = {r["id"]: r["rev"] for r in await tx.fetch("""/* pipeshub:graph.copy_document_relationships_fence */ SELECT id, coalesce(doc->>'contentRev', '') AS rev
                        FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[]) ORDER BY id FOR SHARE""", org, [source_key, target_key])}
                    if held.get(source_key) != fence.source_rev or held.get(target_key) != fence.target_rev:
                        raise CopyFenceError(f"record {target_key} or its source is no longer on the revision the copy was read against")
                # The nodes the source links are held until the commit, as batch_create_edges holds the ones it links (_hold_taxonomy_nodes): with the source being
                # deleted, one of them could go under the copy. One that is gone gets no link.
                await tx.execute("""/* pipeshub:graph.copy_document_relationships */ WITH s AS MATERIALIZED (SELECT * FROM graph.edges e
                      WHERE e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.from_coll = 'records' AND e.from_id = $5),
                    held AS MATERIALIZED (SELECT n.coll, n.id FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = ANY(ARRAY(SELECT DISTINCT s.to_coll FROM s))
                      AND n.id = ANY(ARRAY(SELECT DISTINCT s.to_id FROM s)) ORDER BY n.coll, n.id FOR KEY SHARE)
                    INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                    SELECT s.org_id, s.coll, 'records', $3, s.to_coll, s.to_id, s.ekey,
                           jsonb_strip_nulls(jsonb_build_object('createdAtTimestamp', coalesce(s.doc->'createdAtTimestamp', to_jsonb($4::bigint)),
                                                                'extractedName', s.doc->'extractedName', 'extractedNames', s.doc->'extractedNames'))
                    FROM s JOIN held ON held.coll = s.to_coll AND held.id = s.to_id
                    WHERE EXISTS (SELECT 1 FROM graph.nodes d WHERE d.org_id = $1 AND d.coll = 'records' AND d.id = $3)
                      AND NOT EXISTS (SELECT 1 FROM graph.edges t WHERE t.org_id = $1 AND t.coll = s.coll AND t.from_id = $3 AND t.to_id = s.to_id)
                    ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO NOTHING""", org, colls, target_key, get_epoch_timestamp_in_ms(), source_key)
                return True

            return bool(await self._q(go, transaction, write=True))
        except CopyFenceError:
            raise
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="copy_document_relationships")
            return False

    async def delete_edges_between_collections(self, from_id: str, from_collection: str, edge_collection: str, to_collection: str,
                                               transaction: str | None = None) -> int:
        """``nodeRelations`` is the hierarchy edge, ``recordLinks`` the links (stored in either collection), as the relationship types of the Neo4j provider."""
        org = current_org_id()
        colls, kind = _edge_scope(edge_collection, pair=True)
        return await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.delete_edges_between_collections */ WITH d AS (DELETE FROM graph.edges e WHERE e.org_id = $1
            AND e.coll = ANY($2::text[]) AND e.from_coll = $3 AND e.from_id = $4 AND e.to_coll = $5 AND ($6::int = 0 OR ($6::int = 1 AND e.ekey = '') OR ($6::int = 2 AND (e.coll = 'recordLinks' OR e.ekey <> ''))) RETURNING 1) SELECT count(*) FROM d""",
                                                  org, colls, from_collection, from_id, to_collection, kind), transaction, write=True)

    async def delete_edges_by_relationship_types(self, from_id: str, from_collection: str, collection: str, relationship_types: list[str],
                                                 transaction: str | None = None, *, raise_on_error: bool = False,
                                                 keep_address_matched: bool = False) -> int:
        """``nodeRelations`` is the hierarchy and the links, ``recordLinks`` the links only (Neo4j's ``NODE_RELATION|RECORD_LINK`` and ``RECORD_LINK``)."""
        org = current_org_id()
        colls, kind = _edge_scope(collection)
        try:
            return await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.delete_edges_by_relationship_types */ WITH d AS (DELETE FROM graph.edges e WHERE e.org_id = $1
                AND e.coll = ANY($2::text[]) AND e.from_coll = $3 AND e.from_id = $4 AND e.doc->>'relationshipType' = ANY($5::text[]) AND ($6::int = 0 OR ($6::int = 1 AND e.ekey = '') OR ($6::int = 2 AND (e.coll = 'recordLinks' OR e.ekey <> '')))
                AND (NOT $7::boolean OR NOT e.doc ? 'matchedBy') RETURNING 1)
                SELECT count(*) FROM d""", org, colls, from_collection, from_id, relationship_types, kind, keep_address_matched), transaction, write=True)
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="delete_edges_by_relationship_types")
            return 0

    async def delete_parent_child_edge_to_record(self, record_id: str, transaction: str | None = None) -> bool:
        """Delete the hierarchy edge from a record's parent *record* (a record group's own edge to it stays)."""
        org = current_org_id()
        n = await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.delete_parent_child_edge_to_record */ WITH d AS (DELETE FROM graph.edges e WHERE e.org_id = $1
            AND e.coll = 'nodeRelations' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.from_coll = 'records' AND e.to_coll = 'records' AND e.to_id = $2 RETURNING 1) SELECT count(*) FROM d""",
                                                 org, record_id), transaction, write=True)
        return bool(n)

    async def get_record_group_by_external_id(self, connector_id: str, external_id: str, transaction: str | None = None) -> RecordGroup | None:
        org = current_org_id()
        if isinstance(connector_id, str) and isinstance(external_id, str) and 0 < len(connector_id) <= 200 and 0 < len(external_id) <= 2000:      # the vetted read of graph_0008
            d = await self._one("/* pipeshub:graph.node_by_external */ SELECT node_id, doc FROM graph.node_by_external('recordGroups', $1, $2)", connector_id, external_id, transaction=transaction)
        else:
            d = await self._one("""/* pipeshub:graph.get_record_group_by_external_id */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'recordGroups'
                AND doc->>'connectorId' = $2 AND doc->>'externalGroupId' = $3 LIMIT 1""", org, connector_id, external_id, transaction=transaction)
        return RecordGroup.from_arango_base_record_group(_arango(d, "recordGroups")) if d else None

    async def batch_upsert_record_groups(
        self,
        record_groups: list[RecordGroup],
        transaction: str | None = None
    ) -> None:
        """Batch upsert record groups"""
        current_org_id()    # resolved before the try: a missing org raises, it is not a failed read
        try:
            nodes = [rg.to_arango_base_record_group() for rg in record_groups]
            await self.batch_upsert_nodes(
                nodes,
                collection=CollectionNames.RECORD_GROUPS.value,
                transaction=transaction
            )
        except Exception:
            raise

    async def create_record_group_relation(
        self,
        record_id: str,
        record_group_id: str,
        transaction: str | None = None
    ) -> None:
        """Create BELONGS_TO edge from record to record group"""
        edge = {
            "from_id": record_id,
            "from_collection": CollectionNames.RECORDS.value,
            "to_id": record_group_id,
            "to_collection": CollectionNames.RECORD_GROUPS.value,
            "createdAtTimestamp": get_epoch_timestamp_in_ms(),
            "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
        }

        await self.batch_create_edges(
            [edge],
            collection=CollectionNames.BELONGS_TO.value,
            transaction=transaction
        )

    async def create_record_groups_relation(
        self,
        child_id: str,
        parent_id: str,
        transaction: str | None = None
    ) -> None:
        """Create BELONGS_TO edge from child record group to parent record group"""
        edge = {
            "from_id": child_id,
            "from_collection": CollectionNames.RECORD_GROUPS.value,
            "to_id": parent_id,
            "to_collection": CollectionNames.RECORD_GROUPS.value,
            "createdAtTimestamp": get_epoch_timestamp_in_ms(),
            "updatedAtTimestamp": get_epoch_timestamp_in_ms(),
        }

        await self.batch_create_edges(
            [edge],
            collection=CollectionNames.BELONGS_TO.value,
            transaction=transaction
        )

    async def get_record_group_by_id(
        self,
        record_group_id: str,
        transaction: str | None = None
    ) -> dict | None:
        """Get record group by ID"""
        return await self.get_document(record_group_id, CollectionNames.RECORD_GROUPS.value, transaction)

    async def _ancestor_chains(self, record_id: str, transaction: str | None) -> list[dict]:
        """Every canonical ancestor chain of a record (a child's ``externalParentId`` names its parent's external id or id), as the
        ``{ids, names}`` rows ``select_canonical_chain_names`` picks from; start first, root last."""
        rows = await self._rows("""/* pipeshub:graph.record_ancestor_chains */ WITH RECURSIVE up(ids, names, cur, ext) AS (
              SELECT ARRAY[r.id], ARRAY[r.doc->>'recordName'], r.id, r.doc->>'externalParentId' FROM graph.nodes r
              WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = $2
              UNION ALL
              SELECT up.ids || p.id, up.names || (p.doc->>'recordName'), p.id, p.doc->>'externalParentId' FROM up
              JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'nodeRelations' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.to_coll = 'records' AND e.to_id = up.cur AND e.from_coll = 'records'
              JOIN graph.nodes p ON p.org_id = $1 AND p.coll = 'records' AND p.id = e.from_id
              WHERE up.ext IN (p.doc->>'externalRecordId', p.id) AND NOT p.id = ANY(up.ids) AND cardinality(up.ids) <= 100)
            SELECT ids, names FROM up ORDER BY cardinality(ids) DESC, ids LIMIT $3""", current_org_id(), record_id, PATH_MAX_CANDIDATES, transaction=transaction)
        return [{"ids": list(r["ids"]), "names": list(r["names"])} for r in rows]

    async def get_record_path(self, record_id: str, transaction: str | None = None) -> str | None:
        current_org_id()    # resolved before the try: a missing org raises, it is not a failed read
        try:
            rows = await self._ancestor_chains(record_id, transaction)
            return "/".join(select_canonical_chain_names(rows, ("names",))) if rows else None
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="get_record_path")
            return None

    async def get_record_path_segments(self, record_id: str, transaction: str | None = None, *, raise_on_error: bool = False) -> list[str]:
        current_org_id()    # resolved before the try: a missing org raises, it is not a failed read
        try:
            rows = await self._ancestor_chains(record_id, transaction)
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_record_path_segments")
            return []
        return select_canonical_chain_names(rows, ("names",))

    async def get_record_group_virtual_record_ids(self, record_group_id: str, transaction: str | None = None) -> list[str]:
        """The distinct ``virtualRecordId`` of every record in the group or in a record group nested beneath it. Raises on a query failure: an empty list
        means "holds no content", which a storage move acts on."""
        rows = await self._rows("""/* pipeshub:graph.get_record_group_virtual_record_ids */ WITH RECURSIVE sub(id, depth) AS (SELECT $2::text, 0
              UNION SELECT e.from_id, s.depth + 1 FROM sub s CROSS JOIN (SELECT 'recordGroups'::text AS rg OFFSET 0) t CROSS JOIN LATERAL (SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1
                AND e.coll = 'belongsTo' AND e.from_coll = 'recordGroups' AND e.to_coll = t.rg AND e.to_id = s.id OFFSET 0) e WHERE s.depth < 50)
            SELECT DISTINCT r.doc->>'virtualRecordId' AS v FROM sub JOIN graph.edges b ON b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'records'
              AND b.to_coll = 'recordGroups' AND b.to_id = sub.id
            JOIN graph.nodes r ON r.org_id = $1 AND r.coll = 'records' AND r.id = b.from_id WHERE r.doc->>'virtualRecordId' IS NOT NULL""",
                                current_org_id(), record_group_id, transaction=transaction)
        return [r["v"] for r in rows]

    async def get_record_group_path(self, record_group_id: str, transaction: str | None = None, *, raise_on_error: bool = False) -> list[str]:
        org = current_org_id()
        try:
            rows = await self._rows("""/* pipeshub:graph.record_group_path */ WITH RECURSIVE up(ids, gn, nm, cur) AS (
                  SELECT ARRAY[g.id], ARRAY[g.doc->>'groupName'], ARRAY[g.doc->>'name'], g.id FROM graph.nodes g
                  WHERE g.org_id = $1 AND g.coll = 'recordGroups' AND g.id = $2
                  UNION ALL
                  SELECT up.ids || p.id, up.gn || (p.doc->>'groupName'), up.nm || (p.doc->>'name'), p.id FROM up
                  JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'belongsTo' AND e.from_coll = 'recordGroups' AND e.from_id = up.cur AND e.to_coll = 'recordGroups'
                  JOIN graph.nodes p ON p.org_id = $1 AND p.coll = 'recordGroups' AND p.id = e.to_id
                  WHERE NOT p.id = ANY(up.ids) AND cardinality(up.ids) <= 50)
                SELECT ids, gn, nm FROM up ORDER BY cardinality(ids) DESC, ids LIMIT $3""", org, record_group_id, PATH_MAX_CANDIDATES, transaction=transaction)
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_record_group_path")
            return []
        return select_canonical_chain_names([{"ids": list(r["ids"]), "groupNames": list(r["gn"]), "names": list(r["nm"])} for r in rows], ("groupNames", "names"))

    async def get_descendant_virtual_record_ids(self, record_id: str, transaction: str | None = None) -> list[str]:
        """Virtual record ids of the canonical descendants (children whose ``externalParentId`` names their parent) of a record."""
        rows = await self._rows("""/* pipeshub:graph.get_descendant_virtual_record_ids */ WITH RECURSIVE down(id) AS (
              SELECT $2::text
              UNION
              SELECT c.id FROM down JOIN graph.nodes p ON p.org_id = $1 AND p.coll = 'records' AND p.id = down.id
              JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'nodeRelations' AND e.from_coll = 'records' AND e.from_id = p.id AND e.to_coll = 'records'
                AND e.doc->>'relationshipType' = ANY($3::text[])
              JOIN graph.nodes c ON c.org_id = $1 AND c.coll = 'records' AND c.id = e.to_id AND c.doc->>'externalParentId' IN (p.doc->>'externalRecordId', p.id))
            SELECT DISTINCT d.doc->>'virtualRecordId' AS v FROM down JOIN graph.nodes d ON d.org_id = $1 AND d.coll = 'records' AND d.id = down.id
            WHERE d.id <> $2 AND d.doc->>'virtualRecordId' IS NOT NULL""", current_org_id(), record_id, list(CANONICAL_PARENT_RELATION_TYPES), transaction=transaction)
        return [r["v"] for r in rows]

    async def get_record_parent_info(self, record_id: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        """``{id, type}`` of a record's hierarchy parent (``"record"`` or ``"recordGroup"``; a record over a group), None at the root."""
        org = current_org_id()
        try:
            rows = await self._rows("""/* pipeshub:graph.get_record_parent_info */ SELECT e.from_id AS id, e.from_coll AS coll FROM graph.edges e
                WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.to_coll = 'records' AND e.to_id = $2 AND e.from_coll IN ('records', 'recordGroups')
                ORDER BY (e.from_coll = 'records') DESC, e.from_id LIMIT 1""", org, record_id, transaction=transaction)
            return {"id": rows[0]["id"], "type": "recordGroup" if rows[0]["coll"] == "recordGroups" else "record"} if rows else None
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_record_parent_info")
            return None

    async def get_node_depths_batch(self, parent_id: str, node_ids: list[str], max_depth: int = 3, parent_type: str | None = None) -> dict[str, int]:
        """The shallowest level of each node under a parent (app, record group or record): level 1 is a direct member."""
        org = current_org_id()
        if not node_ids:
            return {}
        safe = max(1, min(int(max_depth), 10))
        rec_depth = max(1, safe - 1)

        async def walk(tx: Tx) -> dict[str, int]:
            was = (await tx.fetchrow(DEPTHS_SORTS_OFF))["was"]
            if parent_type == "app":
                rows = await tx.fetch(DEPTHS_APP, org, parent_id, list(node_ids), rec_depth)
            elif parent_type == "recordGroup":
                rows = await tx.fetch(DEPTHS_GROUP, org, parent_id, list(node_ids), rec_depth)
            else:
                rows = await tx.fetch(DEPTHS_RECORD, org, parent_id, list(node_ids), safe)
            # put back only after an answer: a failed read aborted the transaction, which ends the setting with it, and a statement now would fail too and hide
            # the read's own error (a serialization failure the unit of work retries)
            await tx.fetchval(DEPTHS_SORTS_BACK, was)
            return {r["id"]: int(r["lvl"]) for r in rows}
        got = await kg_hier.answer(self, "depths", None, lambda tx: kg_hier.depths(tx, org, parent_id, parent_type, list(node_ids), safe, rec_depth), walk=walk)
        if got is not None:
            return got
        try:
            return await self._q(walk, None)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_node_depths_batch")
            return {}

    async def delete_records_and_relations(self, record_key: str, *, hard_delete: bool = False, transaction: str | None = None) -> bool:
        """Delete a record and all its relations. False when there was no such record. A raw primitive: children are not re-pointed."""
        org = current_org_id()
        return bool(await self._q(lambda tx: _remove_records(tx, org, [record_key]), transaction, write=True))

    async def _walk_subtree(self, tx: Tx, ids: list[str], connector_id: str | None, follow: list[str], folder_id: str | None, *, include_trashed: bool,
                                live_only: bool) -> tuple[list[str], dict[str, dict], dict[str, dict]]:
        """The roots and the records (with type documents) of the containment subtrees, inside the caller's transaction."""
        org = current_org_id()
        roots = [r["id"] for r in await tx.fetch("""/* pipeshub:graph.records_delete_roots */ WITH RECURSIVE
            below(id) AS (
              SELECT e.to_id FROM graph.edges e WHERE $4::text IS NOT NULL AND e.org_id = $1 AND e.coll = 'nodeRelations'
                AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.from_coll = 'records' AND e.from_id = $4 AND e.to_coll = 'records'
              UNION
              SELECT e.to_id FROM below b JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'nodeRelations' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')
                AND e.from_coll = 'records' AND e.from_id = b.id AND e.to_coll = 'records')
            SELECT n.id FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = ANY($2::text[])
              AND ($5 OR coalesce((n.doc->>'isDeleted')::boolean, false) = false) AND ($3::text IS NULL OR n.doc->>'connectorId' = $3)
              AND ($4::text IS NULL OR n.id IN (SELECT id FROM below))""", org, ids, connector_id, folder_id, include_trashed or not live_only)]
        seen = dict.fromkeys(roots)
        frontier = roots
        while frontier and len(seen) < 1_000_000:
            # single-table statements on arrays, no join: with no statistics yet the planner scans the inner table of a join once per outer row
            cand = [r["id"] for r in await tx.fetch("""/* pipeshub:graph.records_delete_level */ SELECT DISTINCT e.to_id AS id FROM graph.edges e
                WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.from_coll = 'records' AND e.from_id = ANY($2::text[]) AND e.to_coll = 'records'
                  AND e.doc->>'relationshipType' = ANY($3::text[])""", org, frontier, follow)]
            cand = [i for i in cand if i not in seen]
            if connector_id is not None and cand:
                cand = [r["id"] for r in await tx.fetch("""/* pipeshub:graph.records_delete_level_connector */ SELECT id FROM graph.nodes
                    WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[]) AND doc->>'connectorId' = $3""", org, cand, connector_id)]
            frontier = cand
            seen.update(dict.fromkeys(frontier))
        keys = list(seen)
        docs = {r["id"]: _doc(r["doc"]) for r in await tx.fetch("/* pipeshub:graph.records_delete_docs */ SELECT id, doc FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[])", org, keys)}
        links = await tx.fetch("""/* pipeshub:graph.records_delete_type_edges */ SELECT DISTINCT ON (e.from_id) e.from_id AS fid, e.to_coll AS tc, e.to_id AS tid
            FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'isOfType' AND e.from_id = ANY($2::text[]) ORDER BY e.from_id, e.to_id""", org, keys)
        type_docs: dict[tuple[str, str], dict] = {}
        for coll in {r["tc"] for r in links}:
            for r in await tx.fetch("/* pipeshub:graph.records_delete_type_docs */ SELECT id, doc FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[])",
                                    org, coll, [x["tid"] for x in links if x["tc"] == coll]):
                type_docs[(coll, r["id"])] = _doc(r["doc"])
        types = {r["fid"]: type_docs[(r["tc"], r["tid"])] for r in links if (r["tc"], r["tid"]) in type_docs}
        return roots, docs, types

    async def _inventory(self, ids: list[str], connector_id: str | None, follow: list[str], folder_id: str | None, *, include_trashed: bool,
                         live_only: bool, transaction: str | None) -> tuple[list[str], list[tuple[dict, dict | None]]]:
        """The valid roots among ``ids`` and the records (with their type documents) of the containment subtrees under them.

        The subtree is walked a level at a time with array lookups (one statement per level, a handful for a real hierarchy), not as one recursive
        statement: on tables the planner has no statistics for (a first big sync) a recursive join with a per-row lookup was planned as nested scans
        and took 18-20 s for 10k records; a statement per level is the same on any statistics."""
        current_org_id()      # resolved first: a missing org raises
        async def go(tx: Tx) -> tuple[list[str], dict[str, dict], dict[str, dict]]:
            return await self._walk_subtree(tx, ids, connector_id, follow, folder_id, include_trashed=include_trashed, live_only=live_only)

        roots, docs, types = await self._q(go, transaction)
        return roots, [(docs[i], types.get(i)) for i in dict.fromkeys(docs)]

    async def _delete_events(self, recs: list[tuple[dict, dict | None]], refs: dict) -> dict | None:
        payloads = []
        try:
            for rec, typ in recs:
                if not rec.get("virtualRecordId"):
                    continue
                p = await self._create_deleted_record_event_payload(rec, typ or {})
                if p:
                    p["connectorName"], p["origin"] = rec.get("connectorName"), rec.get("origin")
                    if r := refs.get(rec.get("id")):
                        p["taxonomyRefs"] = r
                    payloads.append(p)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False,
                                    op="_delete_events", step="deletion_event_payload")
        return {"eventType": "deleteRecord", "topic": "record-events", "payloads": payloads} if payloads else None

    async def delete_records_recursive(self, record_ids: list[str], connector_id: str, transaction: str | None = None, cascade_children: bool = True,  # noqa: FBT001, FBT002
                                       within_folder_id: str | None = None, *, include_trashed_roots: bool = False) -> dict:
        """Delete records and their owned descendants, scoped by connector (PARENT_CHILD and ATTACHMENT; with ``cascade_children`` False only
        ATTACHMENT, and the survivors that pointed at a deleted root lose that ``externalParentId`` and are reported in ``reparented``)."""
        empty = {"success": True, "deleted_records": [], "failed_records": [], "total_requested": 0, "successfully_deleted": 0, "failed_count": 0, "eventData": None}
        if not record_ids:
            return empty
        org = current_org_id()
        txn = transaction or await self.begin_transaction(read=[], write=[])
        try:
            roots, recs = await self._inventory(record_ids, connector_id, ["PARENT_CHILD", "ATTACHMENT"] if cascade_children else ["ATTACHMENT"],
                                                within_folder_id, include_trashed=include_trashed_roots, live_only=True, transaction=txn)
            keys = [r["id"] for r, _ in recs]
            roots_set = set(roots)
            failed = [{"record_id": rid, "reason": "Validation failed"} for rid in record_ids if rid not in roots_set]
            reparented: list[dict] = []
            peids: list[str] = []
            if not cascade_children and roots:
                peids = list(dict.fromkeys(r.get("externalRecordId") for r, _ in recs if r["id"] in roots_set and r.get("externalRecordId")))
            if peids:
                rows = await self._rows("""/* pipeshub:graph.records_delete_survivors */ SELECT s.id AS record_id, s.doc->>'externalParentId' AS peid,
                      (SELECT g.id FROM graph.edges b JOIN graph.nodes g ON g.org_id = b.org_id AND g.coll = 'recordGroups' AND g.id = b.to_id
                        WHERE b.org_id = s.org_id AND b.coll = 'belongsTo' AND b.from_coll = 'records' AND b.from_id = s.id
                        ORDER BY (g.id = s.doc->>'recordGroupId') DESC, g.id LIMIT 1) AS gid,
                      EXISTS (SELECT 1 FROM graph.edges i WHERE i.org_id = s.org_id AND i.coll = 'inheritPermissions' AND i.from_id = s.id AND i.to_coll = 'records'
                        AND i.to_id = ANY($4::text[])) AS inherits
                    FROM graph.nodes s WHERE s.org_id = $1 AND s.coll = 'records' AND s.doc->>'connectorId' = $2 AND s.doc->>'externalParentId' = ANY($3::text[])
                      AND NOT s.id = ANY($4::text[])""", org, connector_id, peids, keys, transaction=txn)
                reparented = [{"record_id": r["record_id"], "record_group_id": r["gid"], "inherits": bool(r["inherits"]), "parent_external_id": r["peid"]}
                              for r in rows if r["gid"]]
            refs = await deleted_record_taxonomy_refs(self, [r for r, _ in recs], self.logger, transaction=txn)

            async def go(tx: Tx) -> None:
                if reparented:
                    await tx.execute("""/* pipeshub:graph.records_clear_survivor_parents */ UPDATE graph.nodes SET doc = doc - 'externalParentId'
                        WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[])""", org, [r["record_id"] for r in reparented])
                await _remove_records(tx, org, keys)
            await self._q(go, txn, write=True)
            if transaction is None:
                await self.commit_transaction(txn)
            gone = {r.get("externalRecordId") for r, _ in recs}
            reparented = [{k: v for k, v in r.items() if k != "parent_external_id"} for r in reparented if r.get("parent_external_id") in gone]
            return {"success": True, "deleted_records": [_removed(r) for r, _ in recs],
                    "failed_records": failed, "total_requested": len(record_ids), "successfully_deleted": len(roots), "failed_count": len(failed),
                    "eventData": await self._delete_events(recs, refs), "reparented": reparented}
        except BaseException as e:   # a cancel too: the unit must be rolled back and its connection given up
            if transaction is None:
                await self.rollback_transaction(txn)
                if isinstance(e, Exception):
                    error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                            op="delete_records_recursive")
                    return {"success": False, "reason": str(e), "code": 500, "eventData": None}
            raise  # the caller owns the transaction: it needs the real error to roll back and retry

    async def delete_single_record(self, record_id: str, transaction: str | None = None) -> dict:
        """The cleanup of ``delete_records_recursive`` for one live record, with no walk."""
        if not record_id:
            return {"success": True, "deleted_records": [], "failed_records": [], "total_requested": 0, "successfully_deleted": 0, "failed_count": 0, "eventData": None}
        org = current_org_id()
        txn = transaction or await self.begin_transaction(read=[], write=[])
        try:
            roots, recs = await self._inventory([record_id], None, [], None, include_trashed=False, live_only=True, transaction=txn)
            keys = [r["id"] for r, _ in recs]
            refs = await deleted_record_taxonomy_refs(self, [r for r, _ in recs], self.logger, transaction=txn)
            await self._q(lambda tx: _remove_records(tx, org, keys), txn, write=True)
            if transaction is None:
                await self.commit_transaction(txn)
            return {"success": True, "deleted_records": [_removed(r) for r, _ in recs], "failed_records": [],
                    "total_requested": 1, "successfully_deleted": len(roots), "failed_count": 0, "eventData": await self._delete_events(recs, refs)}
        except BaseException as e:   # a cancel too: the unit must be rolled back and its connection given up
            if transaction is None:
                await self.rollback_transaction(txn)
                if isinstance(e, Exception):
                    error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="delete_single_record")
                    return {"success": False, "reason": str(e), "code": 500, "eventData": None}
            raise

    async def _create_deleted_record_event_payload(
        self,
        record: dict,
        file_record: dict | None = None
    ) -> dict:
        """Create deleted record event payload matching Node.js format"""
        try:
            # Get extension and mimeType from file record
            extension = ""
            mime_type = ""
            if file_record:
                extension = file_record.get("extension", "")
                mime_type = file_record.get("mimeType", "")

            return {
                "orgId": record.get(_ORG_FIELD),
                "recordId": record.get("id"),
                "version": record.get("version", 1),
                "extension": extension,
                "mimeType": mime_type,
                "summaryDocumentId": record.get("summaryDocumentId"),
                "virtualRecordId": record.get("virtualRecordId"),
                "connectorId": record.get("connectorId"),
                # A deleted code file's repo is owed an edge build, and by the
                # time indexing handles this event the record is gone.
                "recordGroupId": record.get("recordGroupId"),
                "connectorName": record.get("connectorName"),
                # Only a deleted CODE_FILE changes the graph, not an issue or PR.
                "recordType": record.get("recordType"),
            }
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="_create_deleted_record_event_payload")
            return {}

    async def is_record_descendant_of(self, record_id: str, ancestor_id: str, transaction: str | None = None) -> bool:
        """Whether the record lies below the ancestor over PARENT_CHILD edges between records (one hop or more; a record is not its own descendant unless a cycle says so).
        Read from kg's PARENT_CHILD links for a connector it serves (``kg.hierarchy.pc_ancestor``), else walked."""
        org = current_org_id()

        async def walk(tx: Tx) -> bool:
            return bool(await tx.fetchval("""/* pipeshub:graph.is_record_descendant_of */ WITH RECURSIVE up(id) AS (
                  SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.to_id = $2 AND e.to_coll = 'records' AND e.from_coll = 'records'
                    AND e.doc->>'relationshipType' = 'PARENT_CHILD'
                  UNION
                  SELECT e.from_id FROM up JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'nodeRelations' AND e.to_id = up.id AND e.to_coll = 'records' AND e.from_coll = 'records'
                    AND e.doc->>'relationshipType' = 'PARENT_CHILD')
                SELECT EXISTS (SELECT 1 FROM up WHERE up.id = $3)""", org, record_id, ancestor_id))
        try:
            got = await kg_hier.answer(self, "pc_ancestor", transaction, lambda tx: kg_hier.pc_ancestor(tx, org, record_id, ancestor_id), walk=walk)
            return got if got is not None else await self._q(walk, transaction)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="is_record_descendant_of")
            return False

# ---- the knowledge hub's root listing, parent and trail --------------------------------------------------------------------------
_KH_SORT_FIELDS = ("name", "createdAt", "updatedAt", "nodeType", "origin", "connector", "sizeInBytes")


def _kh_date(doc: dict, source: str, ingest: str) -> Any:  # noqa: ANN401
    """The source's own date for a connector node, the upload's for a collection item."""
    if doc.get("connectorName") == "KB":
        return doc.get(ingest) or 0
    return next((v for v in (doc.get(source), doc.get(ingest)) if v is not None), 0)


def _kh_order(a: dict, b: dict, *, ascending: bool) -> int:
    """The page order: rows without a sort key last, then the key (in the sort direction), then the id."""
    if a["nullRank"] != b["nullRank"]:
        return -1 if a["nullRank"] < b["nullRank"] else 1
    if a["nullRank"] == 0 and a["sortKey"] != b["sortKey"]:
        c = -1 if a["sortKey"] < b["sortKey"] else 1
        return c if ascending else -c
    return (a["id"] > b["id"]) - (a["id"] < b["id"])


_COLL_OF_CODE = {1: "apps", 2: "recordGroups", 3: "records"}


class HubMixin(PgBase):
    async def get_knowledge_hub_filter_options(self, user_key: str, org_id: str, transaction: str | None = None, *,
                                               raise_on_error: bool = False) -> dict[str, list[dict[str, Any]]]:
        """The connector apps the user passes the gate for (a collection is not one), by name. An unreadable gate lists none."""
        org = current_org_id()
        try:
            apps = await self.get_gated_apps(user_key, org_id, transaction=transaction) if org_id == org else []
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_knowledge_hub_filter_options")
            return {"apps": []}
        rows = [{"id": a.get("_key") or a.get("id"), "name": a.get("name"), "type": a.get("type")} for a in apps if (a.get("type") or "") != "KB" and (a.get("_key") or a.get("id"))]
        return {"apps": sorted(rows, key=lambda a: (a.get("name") or "").lower())}

    async def _hub_nodes(self, tx: Tx, org: str, ids: list[str]) -> dict[str, dict]:
        """The hub's node of each id (a record, else a group, else an app), shaped as a step of the trail, with its collection."""
        out: dict[str, dict] = {}
        for n in await tx.fetch(kg_hier.HUB_NODES, org, ids):
            d, coll = _doc(n["doc"]), n["coll"]
            kind = ("folder" if n["is_file"] == "false" else "record") if coll == "records" else "recordGroup" if coll == "recordGroups" else "app"
            sub = d.get("recordType") if coll == "records" else (("COLLECTION" if d.get("connectorName") == "KB" else d.get("groupType") or d.get("connectorName")) if coll == "recordGroups" else d.get("type"))
            out[n["key"]] = {"coll": coll, "id": d.get("id"), "name": d.get("recordName") or d.get("groupName") or d.get("name"), "nodeType": kind, "subType": sub}
        return out

    async def _hub_trail(self, tx: Tx, org: str, node_id: str) -> list[dict[str, Any]]:
        """The trail from the node up to its root, every step's parent in the trail: a record's hierarchy parent, else the group it belongs to, else the app (a
        collection's folders); a group's group, else its app. Of several, the lowest id, except that a record's own group (``recordGroupId``) comes first among its
        groups, then one with a hierarchy edge to it. It stops at a node with no name, and before a node it has passed."""
        trail: list[dict[str, Any]] = []
        seen: set[str] = set()
        cur: str | None = node_id
        while cur and cur not in seen:
            seen.add(cur)
            info = (await self._hub_nodes(tx, org, [cur])).get(cur)
            if not info or not info["id"] or not info["name"]:
                break
            trail.append({k: info[k] for k in ("id", "name", "nodeType", "subType")})
            cur = await tx.fetchval("""/* pipeshub:graph.hub_parent */ SELECT pid FROM (
                  SELECT 1 AS pri, 0 AS sub, e.from_id AS pid FROM graph.edges e WHERE $2 = 'records' AND e.org_id = $1 AND e.coll = 'nodeRelations' AND e.to_coll = 'records'
                    AND e.to_id = $3 AND e.from_coll = 'records' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')
                  UNION ALL SELECT 2, CASE WHEN $2 <> 'records' THEN 0
                      WHEN b.to_id = (SELECT n.doc->>'recordGroupId' FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = $3) THEN 0
                      WHEN EXISTS (SELECT 1 FROM graph.edges h WHERE h.org_id = $1 AND h.coll = 'nodeRelations' AND h.to_coll = 'records' AND h.to_id = $3
                        AND h.from_coll = 'recordGroups' AND h.from_id = b.to_id AND h.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')) THEN 1 ELSE 2 END, b.to_id
                    FROM graph.edges b WHERE $2 <> 'apps' AND b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = $2 AND b.from_id = $3 AND b.to_coll = 'recordGroups'
                  UNION ALL SELECT 3, 0, b.to_id FROM graph.edges b WHERE $2 <> 'apps' AND b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = $2 AND b.from_id = $3
                    AND b.to_coll = 'apps') p
                ORDER BY pri, sub, pid LIMIT 1""", org, info["coll"], cur)
        return trail

    async def _hub_trail_kg(self, tx: Tx, org: str, node_id: str) -> list[dict[str, Any]]:
        """:meth:`_hub_trail` with the steps chosen in kg (``kg.hierarchy.trail``) and their documents read in one statement, as the walk reads each."""
        trail: list[dict[str, Any]] = []
        steps = await kg_hier.trail(tx, org, node_id)
        nodes = await self._hub_nodes(tx, org, [nid for _, nid in steps])
        for coll, nid in steps:
            info = nodes.get(nid)
            if info is not None and info["coll"] != _COLL_OF_CODE[coll]:
                raise kg_hier.Fallback("coll")          # the id names a node of another collection too, which the walk would step to
            if not info or not info["id"] or not info["name"]:
                break
            trail.append({k: info[k] for k in ("id", "name", "nodeType", "subType")})
        return trail

    async def _kh_trail(self, org: str, node_id: str, transaction: str | None) -> list[dict[str, Any]]:
        """The node's trail before any access check: from kg for a connector it serves, else walked."""
        trail = await kg_hier.answer(self, "breadcrumbs", transaction, lambda tx: self._hub_trail_kg(tx, org, node_id),
                                     walk=lambda tx: self._hub_trail(tx, org, node_id))
        return trail if trail is not None else await self._q(lambda tx: self._hub_trail(tx, org, node_id), transaction)

    async def get_knowledge_hub_breadcrumbs(self, node_id: str, user_key: str, org_id: str, transaction: str | None = None) -> list[dict[str, Any]]:
        """The trail from the root to the node, without the ancestors the user cannot see (skipped, not cut off); empty when the node itself is not
        visible or any read fails. The trail is read from kg for a connector it serves (``kg.hierarchy.trail``), else walked."""
        org = current_org_id()
        if org_id != org:
            return []
        try:
            trail = await self._kh_trail(org, node_id, transaction)
            if not trail:
                return []
            visible = (await self.check_access(user_key, org_id, node_ids=[s["id"] for s in trail], transaction=transaction)).node_ids
            return [s for s in reversed(trail) if s["id"] in visible] if trail[0]["id"] in visible else []
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_knowledge_hub_breadcrumbs")
            return []

    async def get_knowledge_hub_parent_node(self, node_id: str, folder_mime_types: list[str], transaction: str | None = None) -> dict[str, Any] | None:
        """The node's parent as ``{id, name, nodeType, subType}``: a group's group (by ``parentId``) else its app (by ``connectorId``); a record's hierarchy
        parent (the lowest id when several), else the group, record or app it belongs to, else what it inherits permissions from (an app for a collection
        item, a group otherwise; the lowest id). Of several it belongs to, its own group (``recordGroupId``) comes first, then one with a hierarchy edge to it,
        then the lowest id."""
        org = current_org_id()

        async def go(tx: Tx) -> dict[str, Any] | None:
            async def node(coll: str, key: str | None) -> dict | None:
                r = await tx.fetchrow("/* pipeshub:graph.hub_parent_doc */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = $3", org, coll, key) if key else None
                return _doc(r["doc"]) if r else None

            if await node("apps", node_id):
                return None
            rg = await node("recordGroups", node_id)
            if rg:
                if rg.get("parentId"):
                    p = await node("recordGroups", rg["parentId"])
                    return {"id": p["id"], "name": p["groupName"], "nodeType": "recordGroup", "subType": p.get("groupType") or p.get("connectorName")} if p and p.get("groupName") else None
                a = await node("apps", rg.get("connectorId"))
                return {"id": a["id"], "name": a["name"], "nodeType": "app", "subType": a.get("type")} if a and a.get("name") else None
            rec = await node("records", node_id)
            if not rec:
                return None
            cid = rec.get("connectorId")
            is_kb = rec.get("connectorName") == "KB" or any((x or {}).get("type") == "KB" for x in (await node("recordGroups", cid), await node("apps", cid)))
            pid = await tx.fetchval("""/* pipeshub:graph.hub_record_parent */ SELECT pid FROM (
                  SELECT 1 AS pri, 0 AS sub, e.from_id AS pid FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.to_coll = 'records' AND e.to_id = $2
                    AND e.from_coll = 'records' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')
                  UNION ALL SELECT 2, CASE WHEN b.to_id = $4 THEN 0 WHEN EXISTS (SELECT 1 FROM graph.edges h WHERE h.org_id = $1 AND h.coll = 'nodeRelations'
                      AND h.to_coll = 'records' AND h.to_id = $2 AND h.from_coll = b.to_coll AND h.from_id = b.to_id
                      AND h.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')) THEN 1 ELSE 2 END, b.to_id
                    FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'records' AND b.from_id = $2
                    AND b.to_coll IN ('recordGroups', 'records', 'apps')
                  UNION ALL SELECT 3, 0, i.to_id FROM graph.edges i WHERE i.org_id = $1 AND i.coll = 'inheritPermissions' AND i.from_coll = 'records' AND i.from_id = $2
                    AND i.to_coll = CASE WHEN $3 THEN 'apps' ELSE 'recordGroups' END) p ORDER BY pri, sub, pid LIMIT 1""",
                                    org, node_id, is_kb, rec.get("recordGroupId"))
            if not pid:
                return None
            if p := await node("records", pid):
                return {"id": p["id"], "name": p["recordName"], "nodeType": "folder" if p.get("mimeType") in folder_mime_types else "record", "subType": p.get("recordType")} if p.get("recordName") else None
            if p := await node("recordGroups", pid):
                return {"id": p["id"], "name": p["groupName"], "nodeType": "recordGroup", "subType": p.get("groupType") or p.get("connectorName")} if p.get("groupName") else None
            p = await node("apps", pid)
            return {"id": p["id"], "name": p["name"], "nodeType": "app", "subType": p.get("type")} if p and p.get("name") else None
        try:
            return await self._q(go, transaction)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_knowledge_hub_parent_node")
            return None

    async def get_knowledge_hub_root_nodes_v2(self, user_key: str, org_id: str, user_app_ids: list[str], limit: int, sort_field: str = "name", sort_dir: str = "ASC", *,
                                              after: dict[str, Any] | None = None, origins: list[str] | None = None, node_types: list[str] | None = None,
                                              only_containers: bool = False, search_query: str | None = None, record_types: list[str] | None = None,
                                              indexing_status: list[str] | None = None, created_at: dict[str, int | None] | None = None,
                                              updated_at: dict[str, int | None] | None = None, size: dict[str, int | None] | None = None,
                                              connector_ids: list[str] | None = None, direction: str = "next", include_ids: bool = False,
                                              transaction: str | None = None, names_only: bool = False,
                                              exclude_app_ids: frozenset[str] = frozenset(), author_ids: list[str] | None = None,
                                              modifier_ids: list[str] | None = None) -> dict[str, Any]:
        """The root listing: the apps among ``user_app_ids`` (a hidden connector left out), filtered, sorted and paged by keyset, in the partitioned shape.
        A read that fails raises: an empty listing would read as "you may see nothing". The apps of one user are few, so the page is cut here, not in SQL."""
        org = current_org_id()
        if direction not in ("next", "prev"):
            raise ValueError(f"Unsupported page direction: {direction!r}.")
        if sort_field not in _KH_SORT_FIELDS:
            raise ValueError(f"Unsupported sort field: {sort_field!r}. Allowed: {sorted(_KH_SORT_FIELDS)}")
        order = (sort_dir or "").strip().upper()
        if order not in ("ASC", "DESC"):
            raise ValueError(f"Unsupported sort order: {sort_dir!r}. Use 'asc' or 'desc'.")
        query = name_query_key(search_query) if search_query else None

        async def go(tx: Tx) -> list[dict]:
            if org_id != org:
                return []
            user = await tx.fetchrow("/* pipeshub:graph.hub_root_user */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND id = $2", org, user_key)
            apps = await tx.fetch("/* pipeshub:graph.hub_root_apps */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = ANY($2::text[])", org, list(user_app_ids))
            if not user:
                return []
            u = _doc(user["doc"])
            kept = [a for a in (_doc(r["doc"]) for r in apps) if (a.get("type") == "KB" or not a.get("hideConnector")) and a["id"] not in exclude_app_ids]
            kbs = [a["id"] for a in kept if a.get("type") == "KB"]
            filled: set[str] = set()
            if kbs and not names_only:
                async with seeks(tx):
                    filled = {r["id"] for r in await tx.fetch(HUB_ROOT_KB_CHILDREN, org, kbs)}
            rows = []
            for a in kept:
                kb = a.get("type") == "KB"
                mine = kb and a.get("createdBy") is not None and a["createdBy"] in (u.get("userId"), u.get("id"))
                rows.append({"id": a["id"], "name": a.get("name"), "nodeType": "app", "parentId": None, "parentType": None, "parentName": None, "parentIsInternal": False,
                             "origin": "COLLECTION" if kb else "CONNECTOR", "connector": a.get("type"), "connectorId": a["id"], "recordType": None, "recordGroupType": None,
                             "indexingStatus": None, "reason": None, "uploadedBy": None, "createdAt": _kh_date(a, "sourceCreatedAtTimestamp", "createdAtTimestamp"),
                             "updatedAt": _kh_date(a, "sourceLastModifiedTimestamp", "updatedAtTimestamp"), "sizeInBytes": None, "mimeType": None, "extension": None,
                             "webUrl": f"/app/{a['id']}", "hideWeburl": None, "sharingStatus": "personal" if mine else "shared" if kb else a.get("scope") or "personal",
                             "isInternal": bool(a.get("isInternal")), "isPlaceholder": False,
                             "hasChildren": a["id"] in filled if kb else (a.get("type") is not None and not names_only), "userRole": None})
            return rows
        rows = await self._q(go, transaction)

        def window(row: dict, field: str, w: dict | None) -> bool:
            return not w or ((w.get("gte") is None or row[field] >= w["gte"]) and (w.get("lte") is None or row[field] <= w["lte"]))
        wanted = [r for r in rows if not r["isPlaceholder"]
                  and (query is None or query in name_query_key(r["name"] or ""))
                  and (not node_types or r["nodeType"] in node_types) and not record_types and not indexing_status
                  and not author_ids and not modifier_ids      # an app has no author or editor
                  and window(r, "createdAt", created_at) and window(r, "updatedAt", updated_at)
                  and not (size and (size.get("gte") is not None or size.get("lte") is not None))      # an app has no size: a size window rules it out
                  and (not origins or r["origin"] in origins) and (not connector_ids or r["id"] in connector_ids)]
        for r in wanted:
            key = r["name"].lower() if sort_field == "name" and r["name"] is not None else r[sort_field]
            r["sortKey"], r["nullRank"] = key, 1 if key is None else 0
        ordered = sorted(wanted, key=functools.cmp_to_key(lambda a, b: _kh_order(a, b, ascending=order == "ASC")))
        total = len(ordered)
        if after is not None:
            boundary = {"nullRank": after["nullRank"], "sortKey": after.get("sortKey"), "id": after["id"]}
            sign = 1 if direction == "next" else -1
            ordered = [r for r in ordered if _kh_order(r, boundary, ascending=order == "ASC") * sign > 0]
        page = ordered[:limit + 1] if direction == "next" else ordered[max(0, len(ordered) - limit - 1):]
        has_more = len(page) > limit
        page = page[:limit] if direction == "next" else page[len(page) - limit:] if has_more else page
        if not names_only and page:
            roles = await self._q(lambda tx: self._app_roles(tx, org, user_key, [r["id"] for r in page]), transaction)
            for r in page:
                r["userRole"] = roles[r["id"]]
        return {"partitions": [{"partitionId": "__root__", "partitionKind": "ROOT", "appId": None, "rows": page,
                                "ids": [{"id": r["id"], "nodeType": r["nodeType"]} for r in wanted] if include_ids else [], "hasMore": has_more, "exhausted": not has_more,
                                "total": None if after is not None else total, "countsByType": None}], "scope": None}
