"""Lookups of records (by address, key, path, thread, status), the listings of a record's descendants and of a group's records, the parent adjacency
for location trails, the move of a record into a group, and a few single-purpose writes.

Every method resolves the ambient org before anything else (and before any ``try``); every statement is a literal with bound parameters, a
variant being a bound flag or a second literal.
"""
from __future__ import annotations

import json
from collections import Counter
from contextlib import nullcontext
from itertools import zip_longest
from typing import TYPE_CHECKING, Any

import msgspec

from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.core.org_context import current_or_system, current_org_id
from app.exceptions.graph_db_exceptions import (
    GraphQueryError,
    PermissionVerificationUnavailableError,
)
from app.models.entities import FileRecord, Record, shown_weburl
from app.services.graph_db.attr_rev import (
    RECORD_FIELDS_A_REPLACE_KEEPS,
    refuse_claims_in_replacement,
)
from app.services.graph_db.common.grant_locks import log_reaped
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.common.typed_record import typed_record
from app.services.graph_db.common.utils import (
    CANONICAL_PARENT_RELATION_TYPES,
    STATS_REASONED_STATUSES,
    build_connector_stats_response,
    file_extension_key,
    jira_issue_browse_url_regex,
    record_status_field,
)
from app.services.graph_db.interface.graph_db_provider import (
    MAX_INDEXED_COPIES_PER_ITEM,
    REF_LINKS_PER_DOC,
    refuse_key_field,
)
from app.services.graph_db.postgres import connector_stats
from app.services.graph_db.postgres.base import (
    _LINK_COLLS,
    PgBase,
    _arango,
    _doc,
    _expected,
    _j,
    _node,
)
from app.services.graph_db.postgres.hierarchy import _EDGE_COLLS, _remove_records
from app.services.graph_db.postgres.kg import hierarchy as kg_hier
from app.services.graph_db.postgres.kg.reader import seeks
from app.services.graph_db.postgres.records import _rec, _uniq, _vis
from app.services.graph_db.postgres.trash import _sweep_edges
from app.services.graph_db.vector_membership_queries import PAGE_RECORD_FIELDS
from app.services.graph_db.version_time_queries import (
    PENDING_PAGE_MAX,
    VERSION_TIME_PAGE_FIELDS,
)
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.core.db import Tx


# The records at web addresses come from graph.records_by_weburl (graph_0017): one index probe per address, at most 10,000 records per address (a
# vetted read has a hard limit) and 1,000 addresses per call, so one statement slices a longer list (a STABLE function reads the snapshot of the
# statement that calls it: one snapshot, with or without the caller's transaction). Each statement also answers `capped`: an address filled its
# 10,000 and may hold more. Then the plain statement below answers alone (it reads every record of the org; kept out of the first statement, whose
# plan would otherwise carry the scan's cost and be compiled by JIT on every call).
PLAIN_BY_WEBURL = """/* pipeshub:graph.get_record_by_weburl */ SELECT doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records'
    AND n.doc->>'webUrl' = $2 AND ($3::text IS NULL OR n.doc->>'orgId' = $3) AND n.doc->>'recordType' <> 'LINK' AND coalesce((n.doc->>'isDeleted')::boolean, false) = false LIMIT 1"""
PLAIN_BY_WEBURLS = """/* pipeshub:graph.get_records_by_weburls */ SELECT id, "recordType", "connectorName", "webUrl", "isDependentNode" FROM (
      SELECT n.id, n.doc->>'recordType' AS "recordType", n.doc->>'connectorName' AS "connectorName", n.doc->>'webUrl' AS "webUrl",
             coalesce((n.doc->>'isDependentNode')::boolean, false) AS "isDependentNode",
             row_number() OVER (PARTITION BY n.doc->>'webUrl' ORDER BY coalesce((n.doc->>'isDependentNode')::boolean, false), n.id) AS rn
      FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.doc->>'webUrl' = ANY($2::text[]) AND n.doc->>'orgId' = $3
        AND n.doc->>'recordType' <> 'LINK' AND NOT coalesce((n.doc->>'isPlaceholder')::boolean, false) AND ($5 OR coalesce((n.doc->>'isDeleted')::boolean, false) = false)) q
    WHERE rn <= $4"""
# The org's records of a source id, whatever connector holds them. ``graph.ref_links`` probes the index on the source id for each one (a condition on a field
# of the documents reads every record of the org under row-level security); it takes ids of at most 200 characters, a longer one is looked up connector by
# connector. The record itself is read by its key, in the order only that index has (``kg.reader.seeks``).
# ``live``: a copy in the trash is given too, so that an item whose copies were cut at ``_COPIES_READ`` is known: it is then looked up connector by connector.
COPIES_OF_ITEMS = """/* pipeshub:graph.get_records_by_external_ids */ SELECT k.node_id AS id, k.doc_id AS external_id, k.connector_name,
      r.doc->>'orgId' = $2 AND coalesce((r.doc->>'isDeleted')::boolean, false) = false AS live
    FROM graph.ref_links($3::text[], $4, $5, $6) k CROSS JOIN LATERAL (SELECT n.id, n.doc FROM graph.nodes n
      WHERE n.org_id = $1 AND n.coll = 'records' AND n.id >= k.node_id ORDER BY n.id LIMIT 1) r
    WHERE k.kind = 'externalRecordId' AND r.id = k.node_id"""
_COPIES_READ = 100      # the most ``graph.ref_links`` gives of one item, in the order of their ids: before it is known which of them count
COPIES_OF_LONG_IDS = """/* pipeshub:graph.get_records_by_external_ids_long */ SELECT c.node_id AS id, c.external_id, c.doc->>'connectorName' AS connector_name
    FROM graph.nodes a CROSS JOIN LATERAL graph.records_by_external_ids(a.id, $3::text[]) c
    WHERE a.org_id = $1 AND a.coll = 'apps' AND c.doc->>'orgId' = $2 AND coalesce((c.doc->>'isDeleted')::boolean, false) = false"""
# The link records' holders: each link's edges, then each edge's holder, read by their keys. Joined, on an org that the statistics do not know
# yet (put at a row) the planner crossed every record of the org with every link record of it: 86 million rows for 10,000 links, 12 s, or past
# the statement timeout. OFFSET 0 keeps each probe its own subquery, run per row in this order; the collections come from ``k`` because a
# literal implies the predicate of every partial index on them, and a scan of one bounded by the org alone costs as little as the key probe.
PLAIN_LINKING = """/* pipeshub:graph.get_records_linking_to_weburls */ SELECT DISTINCT h.id FROM graph.nodes link
    CROSS JOIN (SELECT 'records'::text AS rec, 'nodeRelations'::text AS rel OFFSET 0) k
    CROSS JOIN LATERAL (SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = k.rel AND e.to_coll = 'records' AND e.to_id = link.id
        AND e.doc->>'relationshipType' = 'PARENT_CHILD' AND e.from_coll = 'records' OFFSET 0) e
    CROSS JOIN LATERAL (SELECT h.id FROM graph.nodes h WHERE h.org_id = $1 AND h.coll = k.rec AND h.id = e.from_id
        AND h.doc->>'orgId' = $3 AND coalesce((h.doc->>'isDeleted')::boolean, false) = false AND ($5::text IS NULL OR h.id > $5) OFFSET 0) h
    WHERE link.org_id = $1 AND link.coll = 'records' AND link.doc->>'webUrl' = ANY($2::text[]) AND link.doc->>'orgId' = $3
      AND link.doc->>'recordType' = 'LINK' AND link.doc->>'connectorName' = ANY($4::text[]) AND coalesce((link.doc->>'isDeleted')::boolean, false) = false
    ORDER BY h.id LIMIT $6"""


# The link holders' statements read each link's edges by a probe of the edges' leaf for that link. Statistics taken while a leaf held almost nothing
# (a new install's, a test database's leaves; ANALYZE as autovacuum or a maintenance pass runs it) make a scan of the whole leaf look cheaper than a
# probe of its index, once per link: thousands of scans. Sequential and bitmap scans are off for the statement (as the code graph's hop page is
# profiled), so only the keyed probes can answer; the settings are local to the transaction and are put back for a caller's transaction once the
# statement has answered (a failed statement aborts it, which ends them; a statement then would fail too and hide the first error).
LINKING_PROFILE = """/* pipeshub:graph.linking_profile */ SELECT w.s, w.b, set_config('enable_seqscan', 'off', true), set_config('enable_bitmapscan', 'off', true)
    FROM (SELECT current_setting('enable_seqscan') AS s, current_setting('enable_bitmapscan') AS b OFFSET 0) w"""
LINKING_RESTORE = "/* pipeshub:graph.linking_restore */ SELECT set_config('enable_seqscan', $1, true), set_config('enable_bitmapscan', $2, true)"


def _typed(rec_raw: Any, typ_raw: Any) -> Record:  # noqa: ANN401
    """The typed record; a record with no type document is the base record (the Neo4j provider would drop the whole listing)."""
    rec = _rec(rec_raw)
    if not typ_raw:
        return Record.from_arango_base_record(rec)
    return typed_record(rec, _arango(_doc(typ_raw), ""))


def _doc_list(v: Any) -> list:  # noqa: ANN401
    return msgspec.json.decode(v) if isinstance(v, str) else list(v or [])


def _vis_code(v: RecordVisibility) -> int:
    return _vis(v)



# The record counts of ``get_connector_stats``, one statement per kind: a collection's records belong to its app; a connector's, to the record groups that chain up to
# its app (10 hops at most). Written as one statement with the kind as a parameter, ``e.to_id IN (SELECT id FROM g)`` sat inside an OR: a sublink is pulled up into a
# semi-join only at the top level of WHERE, so it stayed a filter and the plan read every records->belongsTo edge of the organisation (624 ms at 1M records for a
# connector with no groups, 0.2 ms as its own statement). Each record and its stage state are read by their keys (a LIMIT subquery is not flattened into a join):
# joined, the planner hashed a scan of every record (or stage state) of the organisation whenever it guessed the connector held many. A connector's record edges are
# read group by group for the same reason (OFFSET 0 keeps each group's read its own subquery): as ``to_id IN (SELECT id FROM g)`` the planner hashed every
# records->belongsTo edge of the organisation whenever it guessed the groups were many, and a recursive CTE's estimate is a guess (ten times its recursive step).
# The groups below a group are read the same way, and there the collection comes from ``t`` (OFFSET 0 keeps it a subquery): with both names written out the conditions
# imply the predicate of edges_group_parent, which holds these edges by the child, and for an organisation the statistics do not know yet a scan of all of them cost the
# same as the key. The same step is in connector_stats.SUBTREE, record_group_nested and get_record_group_virtual_record_ids.
# The collections come from ``k`` (OFFSET 0 keeps it a subquery) and not from literals: ``coll = 'stageStates'`` implies the predicate of every partial index on
# that collection (nodes_stage_page, _revision, _status, and the records ones for 'records'), each leads with org_id, and on an organisation the statistics put at a
# row or two a scan of such an index bounded by the org alone cost the same as the key probe. A collection known only at run time leaves the primary key.
# The stage state's key is computed with the record (``n.sid``) and compared as a plain value: written as ``x.id = (n.doc->>...) || ...`` inside the lateral,
# PostgreSQL 17.12 and 18.7 kept it as a filter on graph.nodes (row security; ``->>`` and ``||`` are not leakproof) and read every stage state of the org.
STATS_KB = """/* pipeshub:graph.get_connector_stats */ WITH r AS (SELECT DISTINCT e.from_id AS id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo'
        AND e.from_coll = 'records' AND e.to_coll = 'apps' AND e.to_id = $2)
    SELECT n.doc->>'recordType' AS "recordType", n.doc->>'indexingStatus' AS "indexingStatus", n.doc->>'extractionStatus' AS "extractionStatus",
           s.doc->>'status' AS "entitiesStatus", CASE WHEN n.doc->>'indexingStatus' = ANY($4::text[]) THEN n.doc->>'reason' END AS reason, count(*) AS cnt
    FROM r CROSS JOIN (SELECT 'records'::text AS rec, 'stageStates'::text AS st OFFSET 0) k
    CROSS JOIN LATERAL (SELECT x.doc, (x.doc->>'virtualRecordId') || ':' || (x.doc->>'contentRev') || ':entities' AS sid FROM graph.nodes x
        WHERE x.org_id = $1 AND x.coll = k.rec AND x.id = r.id LIMIT 1) n
    LEFT JOIN LATERAL (SELECT x.doc FROM graph.nodes x WHERE x.org_id = $1 AND x.coll = k.st AND x.id = n.sid LIMIT 1) s ON true
    WHERE coalesce((n.doc->>'isInternal')::boolean, false) = false AND coalesce((n.doc->>'isPlaceholder')::boolean, false) = false
      AND coalesce((n.doc->>'isDeleted')::boolean, false) = false AND NOT coalesce(n.doc->>'mimeType', '') = ANY($3::text[])
    GROUP BY 1, 2, 3, 4, 5"""
STATS_CONNECTOR = """/* pipeshub:graph.get_connector_stats */ WITH RECURSIVE g(id, depth) AS (
      SELECT e.from_id, 1 FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.from_coll = 'recordGroups' AND e.to_coll = 'apps' AND e.to_id = $2
      UNION SELECT e.from_id, g.depth + 1 FROM g CROSS JOIN (SELECT 'recordGroups'::text AS rg OFFSET 0) t CROSS JOIN LATERAL (SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1
        AND e.coll = 'belongsTo' AND e.from_coll = 'recordGroups' AND e.to_coll = t.rg AND e.to_id = g.id OFFSET 0) e WHERE g.depth < 10),
    r AS (SELECT DISTINCT e.from_id AS id FROM (SELECT DISTINCT id FROM g) g CROSS JOIN LATERAL (SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1
        AND e.coll = 'belongsTo' AND e.from_coll = 'records' AND e.to_coll = 'recordGroups' AND e.to_id = g.id OFFSET 0) e)
    SELECT n.doc->>'recordType' AS "recordType", n.doc->>'indexingStatus' AS "indexingStatus", n.doc->>'extractionStatus' AS "extractionStatus",
           s.doc->>'status' AS "entitiesStatus", CASE WHEN n.doc->>'indexingStatus' = ANY($4::text[]) THEN n.doc->>'reason' END AS reason, count(*) AS cnt
    FROM r CROSS JOIN (SELECT 'records'::text AS rec, 'stageStates'::text AS st OFFSET 0) k
    CROSS JOIN LATERAL (SELECT x.doc, (x.doc->>'virtualRecordId') || ':' || (x.doc->>'contentRev') || ':entities' AS sid FROM graph.nodes x
        WHERE x.org_id = $1 AND x.coll = k.rec AND x.id = r.id LIMIT 1) n
    LEFT JOIN LATERAL (SELECT x.doc FROM graph.nodes x WHERE x.org_id = $1 AND x.coll = k.st AND x.id = n.sid LIMIT 1) s ON true
    WHERE coalesce((n.doc->>'isInternal')::boolean, false) = false AND coalesce((n.doc->>'isPlaceholder')::boolean, false) = false
      AND coalesce((n.doc->>'isDeleted')::boolean, false) = false AND NOT coalesce(n.doc->>'mimeType', '') = ANY($3::text[])
    GROUP BY 1, 2, 3, 4, 5"""

# The stored reasons of the records the kept counts hold under a reasoned status: graph.stats_records keeps no reason. Through the vetted read the progress
# counts use (count_connector_records_by_status): row-level security keeps a plain statement from the connector's index.
STATS_REASONS = """/* pipeshub:graph.get_connector_stats_reasons */ SELECT status AS "indexingStatus", reason, cnt
    FROM graph.records_count_by_status($1, $2::text[], $3::text[], true)"""


# get_linked_records under date bounds: the undated statement with each linked record (``v``) held to $5..$8 (created gte/lte, updated gte/lte;
# NULL bounds nothing) on its date as the knowledge hub listing dates it (kg ``listing_ts``): its own date when it has one, else when it was synced or
# added, else 0. A value that is not a number is missing (NULL), which no bound admits.
_LINKED_DATED_SQL = """/* pipeshub:graph.get_linked_records_dated */ SELECT DISTINCT ON (v.id, x.rt) v.id, v.doc, x.rt,
                  EXISTS (SELECT 1 FROM graph.edges c WHERE c.org_id = v.org_id AND c.coll = 'nodeRelations' AND c.from_coll = 'records' AND c.from_id = v.id
                          AND c.to_coll = 'records' AND c.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')) AS has_children
                FROM graph.nodes s JOIN LATERAL (
                  SELECT e.to_id AS other, e.doc->>'relationshipType' AS rt FROM graph.edges e WHERE e.org_id = s.org_id AND (e.coll = 'recordLinks' OR (e.coll = 'nodeRelations' AND e.ekey <> '')) AND e.from_coll = 'records'
                    AND e.from_id = s.id AND e.to_coll = 'records' AND e.doc->>'relationshipType' = ANY($4::text[])
                  UNION ALL
                  SELECT e.from_id, e.doc->>'relationshipType' FROM graph.edges e WHERE e.org_id = s.org_id AND (e.coll = 'recordLinks' OR (e.coll = 'nodeRelations' AND e.ekey <> '')) AND e.to_coll = 'records'
                    AND e.to_id = s.id AND e.from_coll = 'records' AND e.doc->>'relationshipType' = ANY($4::text[])) x ON true
                JOIN graph.nodes v ON v.org_id = s.org_id AND v.coll = 'records' AND v.id = x.other AND v.doc->>'orgId' = $3 AND coalesce((v.doc->>'isDeleted')::boolean, false) = false
                  AND ($5::bigint IS NULL OR (CASE WHEN coalesce(jsonb_typeof(v.doc->'sourceCreatedAtTimestamp'), 'null') = 'null' THEN coalesce((CASE WHEN jsonb_typeof(v.doc->'createdAtTimestamp') = 'number' THEN (v.doc->>'createdAtTimestamp')::numeric END), CASE WHEN coalesce(jsonb_typeof(v.doc->'createdAtTimestamp'), 'null') = 'null' THEN 0 END) ELSE (CASE WHEN jsonb_typeof(v.doc->'sourceCreatedAtTimestamp') = 'number' THEN (v.doc->>'sourceCreatedAtTimestamp')::numeric END) END) >= $5)
                  AND ($6::bigint IS NULL OR (CASE WHEN coalesce(jsonb_typeof(v.doc->'sourceCreatedAtTimestamp'), 'null') = 'null' THEN coalesce((CASE WHEN jsonb_typeof(v.doc->'createdAtTimestamp') = 'number' THEN (v.doc->>'createdAtTimestamp')::numeric END), CASE WHEN coalesce(jsonb_typeof(v.doc->'createdAtTimestamp'), 'null') = 'null' THEN 0 END) ELSE (CASE WHEN jsonb_typeof(v.doc->'sourceCreatedAtTimestamp') = 'number' THEN (v.doc->>'sourceCreatedAtTimestamp')::numeric END) END) <= $6)
                  AND ($7::bigint IS NULL OR (CASE WHEN coalesce(jsonb_typeof(v.doc->'sourceLastModifiedTimestamp'), 'null') = 'null' THEN coalesce((CASE WHEN jsonb_typeof(v.doc->'updatedAtTimestamp') = 'number' THEN (v.doc->>'updatedAtTimestamp')::numeric END), CASE WHEN coalesce(jsonb_typeof(v.doc->'updatedAtTimestamp'), 'null') = 'null' THEN 0 END) ELSE (CASE WHEN jsonb_typeof(v.doc->'sourceLastModifiedTimestamp') = 'number' THEN (v.doc->>'sourceLastModifiedTimestamp')::numeric END) END) >= $7)
                  AND ($8::bigint IS NULL OR (CASE WHEN coalesce(jsonb_typeof(v.doc->'sourceLastModifiedTimestamp'), 'null') = 'null' THEN coalesce((CASE WHEN jsonb_typeof(v.doc->'updatedAtTimestamp') = 'number' THEN (v.doc->>'updatedAtTimestamp')::numeric END), CASE WHEN coalesce(jsonb_typeof(v.doc->'updatedAtTimestamp'), 'null') = 'null' THEN 0 END) ELSE (CASE WHEN jsonb_typeof(v.doc->'sourceLastModifiedTimestamp') = 'number' THEN (v.doc->>'sourceLastModifiedTimestamp')::numeric END) END) <= $8)
                WHERE s.org_id = $1 AND s.coll = 'records' AND s.id = $2 AND s.doc->>'orgId' = $3 ORDER BY v.id, x.rt LIMIT 500"""


class LookupsMixin(PgBase):
    async def _lrows(self, sql: str, *args: Any, transaction: str | None = None, write: bool = False, by_key: bool = False, tx: Tx | None = None) -> list:  # noqa: ANN401
        """``by_key``: a read whose parts each ask for their index's order, under kg.reader.seeks, so that no plan of it depends on statistics.
        ``tx``: the open unit to read in."""
        async def read(tx: Tx) -> list:
            async with seeks(tx) if by_key else nullcontext():
                return await tx.fetch(sql, *args)
        if tx is not None:
            return await read(tx)
        if not by_key:
            return await self._q(read, transaction, write=write)
        if transaction:
            return await self._txn(transaction).run(read)
        return await self._db.run(read, idempotent=True, jobs=current_or_system().kind == "system")      # idempotent: as in _keyed_rows

    async def _at_addresses(self, sql: str, args: tuple, plain: str, plain_args: tuple, transaction: str | None, *, keyed: bool = False) -> list:
        """The rows of ``sql`` (over graph.records_by_weburl; it answers ``capped`` on its first row); when an address filled the function's
        limit, the rows of the plain statement alone. ``keyed``: each statement under LINKING_PROFILE."""
        rows = await self._keyed_rows(sql, args, transaction) if keyed else await self._lrows(sql, *args, transaction=transaction)
        if rows and rows[0].get("capped"):
            return await self._keyed_rows(plain, plain_args, transaction) if keyed else await self._lrows(plain, *plain_args, transaction=transaction)
        return rows

    async def _keyed_rows(self, sql: str, args: tuple, transaction: str | None) -> list:
        async def read(tx: Tx) -> list:
            was = await tx.fetchrow(LINKING_PROFILE)
            rows = await tx.fetch(sql, *args)
            if transaction is not None:      # the caller's transaction goes on with the settings it had
                await tx.fetchval(LINKING_RESTORE, was["s"], was["b"])
            return rows
        if transaction:
            return await self._txn(transaction).run(read)
        # a read of its own: idempotent, so a connection lost after the profile's statement is still retried (with that statement done, the unit would
        # otherwise count as one that did work and give the retry up)
        return await self._db.run(read, idempotent=True, jobs=current_or_system().kind == "system")

    async def get_record_by_weburl(self, weburl: str, org_id: str | None = None, transaction: str | None = None) -> Record | None:
        """By exact web URL; LINK records are skipped."""
        org = current_org_id()      # the vetted read answers for the org of the unit of work; a missing org raises here, before the try
        if weburl is None:
            return None
        try:
            # graph_0017: a plain statement under row security reaches no index on the address, so it read every record of the org
            rows = await self._at_addresses("""/* pipeshub:graph.get_record_by_weburl */ WITH f AS MATERIALIZED (SELECT r.doc FROM graph.records_by_weburl(ARRAY[$1]::text[]) r),
                  q AS (SELECT f.doc FROM f WHERE ($2::text IS NULL OR f.doc->>'orgId' = $2) AND f.doc->>'recordType' <> 'LINK'
                    AND coalesce((f.doc->>'isDeleted')::boolean, false) = false LIMIT 1)
                SELECT c.capped, q.doc FROM (SELECT count(*) >= 10000 AS capped FROM f) c LEFT JOIN q ON true""",
                                            (weburl, org_id or None), PLAIN_BY_WEBURL, (org, weburl, org_id or None), transaction)
            d = _doc(rows[0]["doc"]) if rows and rows[0]["doc"] is not None else None
            return Record.from_arango_base_record(_arango(d, "records")) if d else None
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="get_record_by_weburl")
            return None

    async def get_record_by_issue_key(self, connector_id: str, issue_key: str, transaction: str | None = None) -> Record | None:
        current_org_id()      # the vetted read answers for the org of the unit of work; a missing org raises here, before the try
        if not connector_id:
            return None
        try:
            # graph_0014: a plain statement under row security reaches no index on the address, so it read every record of the org
            d = await self._one("/* pipeshub:graph.record_by_issue_url */ SELECT doc FROM graph.record_by_issue_url($1, $2)",
                                connector_id, jira_issue_browse_url_regex(issue_key), transaction=transaction)
            return Record.from_arango_base_record(_arango(d, "records")) if d else None
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_record_by_issue_key", connector_id=connector_id)
            return None

    async def get_record_by_conversation_index(self, connector_id: str, conversation_index: str, thread_id: str, org_id: str, user_id: str,
                                               transaction: str | None = None) -> Record | None:
        """A mail record of this thread the user owns (a permission edge of role OWNER on it or on an ancestor it inherits from, up to 8 hops), from the user
        or from a source account the user is linked to in this connector."""
        org = current_org_id()
        try:
            d = await self._one("""/* pipeshub:graph.get_record_by_conversation_index */ WITH RECURSIVE m AS (
                  SELECT r.id, r.doc FROM graph.nodes r JOIN graph.edges e ON e.org_id = r.org_id AND e.coll = 'isOfType' AND e.from_coll = 'records' AND e.from_id = r.id
                  JOIN graph.nodes t ON t.org_id = e.org_id AND t.coll = 'mails' AND t.id = e.to_id
                  WHERE r.org_id = $1 AND r.coll = 'records' AND r.doc->>'connectorId' = $2 AND r.doc->>'orgId' = $3
                    AND t.doc->>'conversationIndex' = $4 AND t.doc->>'threadId' = $5),
                up(rid, cur_coll, cur, d) AS (
                  SELECT m.id, 'records'::text, m.id, 0 FROM m
                  UNION
                  SELECT up.rid, i.to_coll, i.to_id, up.d + 1 FROM up JOIN graph.edges i ON i.org_id = $1 AND i.coll = 'inheritPermissions'
                    AND i.from_coll = up.cur_coll AND i.from_id = up.cur WHERE up.d < 8),
                me AS (SELECT u.id FROM graph.nodes u WHERE u.org_id = $1 AND u.coll = 'users' AND u.doc->>'userId' = $6),
                holders(coll, id) AS (SELECT 'users'::text, me.id FROM me
                  UNION SELECT l.to_coll, l.to_id FROM me JOIN graph.edges l ON l.org_id = $1 AND l.coll = 'authenticatedAs' AND l.from_coll = 'users' AND l.from_id = me.id
                    AND l.to_coll = 'sourceAccounts' AND l.doc->>'connectorId' = $2
                    JOIN graph.nodes s ON s.org_id = l.org_id AND s.coll = l.to_coll AND s.id = l.to_id AND coalesce(s.doc->>'state', '') <> 'withdrawn')
                SELECT m.doc FROM m WHERE EXISTS (SELECT 1 FROM up JOIN graph.edges p ON p.org_id = $1 AND p.coll = 'permission' AND p.to_coll = up.cur_coll AND p.to_id = up.cur
                    AND p.doc->>'role' = 'OWNER' AND p.doc->>'type' = 'USER'
                  JOIN holders h ON h.coll = p.from_coll AND h.id = p.from_id WHERE up.rid = m.id) LIMIT 1""",
                                org, connector_id, org_id, conversation_index, thread_id, user_id, transaction=transaction)
            return Record.from_arango_base_record(_arango(d, "records")) if d else None
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_record_by_conversation_index")
            return None

    async def get_record_by_path(self, connector_id: str, path: list[str], external_record_group_id: str, transaction: str | None = None) -> dict | None:
        """The record at ``path`` (folder names from the group's top-level folder down) in a record group of the connector."""
        if not path:
            return None
        org = current_org_id()
        try:
            d = await self._one("""/* pipeshub:graph.get_record_by_path */ WITH RECURSIVE w(id, i) AS (
                  SELECT n.id, 1 FROM graph.nodes g JOIN graph.edges b ON b.org_id = g.org_id AND b.coll = 'belongsTo' AND b.to_coll = 'recordGroups' AND b.to_id = g.id
                  JOIN graph.nodes n ON n.org_id = b.org_id AND n.coll = 'records' AND n.id = b.from_id
                  WHERE g.org_id = $1 AND g.coll = 'recordGroups' AND g.doc->>'externalGroupId' = $3
                    AND EXISTS (WITH RECURSIVE up(coll, id, d) AS (SELECT 'recordGroups'::text, g.id, 0
                                  UNION SELECT u.to_coll, u.to_id, up.d + 1 FROM up JOIN graph.edges u ON u.org_id = $1 AND u.coll = 'belongsTo' AND u.from_coll = up.coll
                                    AND u.from_id = up.id WHERE up.d < 20)
                                SELECT 1 FROM up WHERE up.coll = 'apps' AND up.id = $2 AND up.d >= 1)
                    AND n.doc->>'recordName' = ($4::text[])[1] AND n.doc->>'externalParentId' IS NULL
                    AND n.doc->>'recordType' = 'FILE' AND n.doc->>'mimeType' = 'text/directory'
                  UNION ALL
                  SELECT c.id, w.i + 1 FROM w JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'nodeRelations' AND e.from_coll = 'records' AND e.from_id = w.id
                    AND e.doc->>'relationshipType' = 'PARENT_CHILD'
                  JOIN graph.nodes c ON c.org_id = $1 AND c.coll = 'records' AND c.id = e.to_id
                  WHERE w.i < cardinality($4::text[]) AND c.doc->>'recordName' = ($4::text[])[w.i + 1])
                SELECT n.doc FROM w JOIN graph.nodes n ON n.org_id = $1 AND n.coll = 'records' AND n.id = w.id WHERE w.i = cardinality($4::text[]) LIMIT 1""",
                                org, connector_id, external_record_group_id, list(path), transaction=transaction)
            return _arango(d, "records") if d else None
        except Exception as e:
            raise GraphQueryError(f"Could not look up the record at path {path}") from e

    async def get_records_by_file_path(self, connector_id: str, path: str, transaction: str | None = None) -> list[Record]:
        org = current_org_id()
        try:
            rows = await self._lrows("""/* pipeshub:graph.get_records_by_file_path */ SELECT r.doc FROM graph.nodes f JOIN graph.nodes r ON r.org_id = f.org_id AND r.coll = 'records'
                AND r.id = f.id WHERE f.org_id = $1 AND f.coll = 'files' AND f.doc->>'path' = $2 AND r.doc->>'connectorId' = $3""",
                                    org, path, connector_id, transaction=transaction)
            return [Record.from_arango_base_record(_rec(r["doc"])) for r in rows]
        except Exception as e:
            raise GraphQueryError(f"Could not look up records at path {path}") from e

    async def get_records_by_record_type(self, connector_id: str, record_type: str, transaction: str | None = None) -> list[Record]:
        rows = await self._lrows("""/* pipeshub:graph.get_records_by_record_type */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'records'
            AND doc->>'connectorId' = $2 AND doc->>'recordType' = $3""", current_org_id(), connector_id, record_type, transaction=transaction)
        return [Record.from_arango_base_record(_rec(r["doc"])) for r in rows]

    async def get_records_by_status(self, org_id: str, connector_id: str, status_filters: list[str] | None, limit: int | None = None, offset: int = 0,
                                    transaction: str | None = None, record_group_id: str | None = None, is_placeholder: bool | None = None,
                                    after_key: str | None = None, exclude_statuses: list[str] | None = None,
                                    visibility: RecordVisibility = RecordVisibility.LIVE, status_field: str = "indexingStatus") -> list[Record]:
        """Records by status (None or empty: any), keyset-paged by ``after_key``; a read that fails raises GraphQueryError.

        The ids are limited in id order before the records are read with their types (``_listed_records``). One with no type is not a record: when
        a page held any, the next page fills the answer.

        Every statement reads one snapshot, so an empty answer means that at one moment nothing matched: the vector store's maintenance takes it for
        an idle connector. In a caller's transaction, which sees each commit as it comes, it means only that what matched at first has stopped since."""
        if offset:
            raise ValueError("get_records_by_status pages by after_key; an offset re-reads every earlier page")
        attr = record_status_field(status_field)      # a known field name, bound as a parameter
        if any(x is None for x in status_filters or []):
            raise ValueError("status_filters holds a None: pass None or [] for any status")
        rules = (current_org_id(), org_id, connector_id, list(dict.fromkeys(status_filters or [])), record_group_id, is_placeholder, exclude_statuses, attr,
                 _vis_code(visibility))

        async def listing(tx: Tx) -> list[Record]:
            if record_group_id and len(record_group_id) <= 200 and len(after_key or "") <= 200 and (limit is None or limit > 0):
                found = await self._records_of_group(tx, rules, limit, record_group_id, after_key)
                if found is not None:
                    return found
            out: list[Record] = []
            after, page = after_key, max(limit, 100) if limit and limit > 0 else limit
            while True:
                rows = await self._lrows("""/* pipeshub:graph.get_records_by_status */ SELECT n.id FROM graph.nodes n
                  WHERE n.org_id = $1 AND n.coll = 'records' AND n.doc->>'orgId' = $2 AND n.doc->>'connectorId' = $3
                    AND (coalesce(cardinality($4::text[]), 0) = 0 OR n.doc->>$8::text = ANY($4::text[])) AND ($9::int = 0 OR (coalesce(n.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb) = ($9::int = 1))
                    AND ($5::text IS NULL OR n.doc->>'recordGroupId' = $5)
                    AND ($6::boolean IS NULL OR (coalesce(n.doc->'isPlaceholder', 'null'::jsonb) = 'true'::jsonb) = $6)
                    AND ($7::text[] IS NULL OR NOT coalesce(n.doc->>'indexingStatus', '') = ANY($7::text[])) AND ($10::text IS NULL OR n.id > $10)
                  ORDER BY n.id LIMIT $11::int""", *rules, after, page, tx=tx)
                out += await self._listed_records(tx, rules, [r["id"] for r in rows])
                if page is None or len(rows) < page or len(out) >= limit:
                    return out[:limit]
                after = rows[-1]["id"]
        try:
            if transaction:
                return await self._txn(transaction).run(listing)
            return await self._db.run(listing, isolation="repeatable_read", idempotent=True, jobs=current_or_system().kind == "system")      # idempotent: as in _keyed_rows
        except Exception as e:
            raise GraphQueryError(f"Could not list records for connector {connector_id}") from e

    async def _listed_records(self, tx: Tx, rules: tuple, ids: list[str]) -> list[Record]:
        """These records with their types, in the order of ``ids``. A record and its type are written together, so one statement reads both, and the
        listing's rules again: in a caller's transaction, a record saved since its id was read is listed as saved, or not at all when it no longer
        matches.

        The record and its type edge are each a range of one id in the primary key's order, read under kg.reader.seeks: as an equality the edges'
        index by target answers too, and with no statistics, or ones that do not know the org, the planner took it once the primary key was a level
        deeper and read every type edge of the org for each record. A statement of its own: under those settings the page of ids would walk the
        whole org by key instead of sorting the few records it wants."""
        rows = await self._lrows("""/* pipeshub:graph.listed_records */ SELECT n.doc AS rec, ty.doc AS typ FROM unnest($10::text[]) WITH ORDINALITY AS x(id, place)
                CROSS JOIN LATERAL (SELECT n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.id >= x.id AND n.id <= x.id
                  ORDER BY n.coll, n.id OFFSET 0) n
                CROSS JOIN LATERAL (SELECT t.doc FROM graph.edges e
                    CROSS JOIN LATERAL (SELECT t.doc FROM graph.nodes t WHERE t.org_id = e.org_id AND t.coll = e.to_coll AND t.id = e.to_id OFFSET 0) t
                  WHERE e.org_id = $1 AND e.coll = 'isOfType' AND e.from_id >= x.id AND e.from_id <= x.id AND e.from_coll = 'records' ORDER BY e.from_id LIMIT 1) ty
                WHERE n.doc->>'orgId' = $2 AND n.doc->>'connectorId' = $3
                    AND (coalesce(cardinality($4::text[]), 0) = 0 OR n.doc->>$8::text = ANY($4::text[])) AND ($9::int = 0 OR (coalesce(n.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb) = ($9::int = 1))
                    AND ($5::text IS NULL OR n.doc->>'recordGroupId' = $5)
                    AND ($6::boolean IS NULL OR (coalesce(n.doc->'isPlaceholder', 'null'::jsonb) = 'true'::jsonb) = $6)
                    AND ($7::text[] IS NULL OR NOT coalesce(n.doc->>'indexingStatus', '') = ANY($7::text[]))
                ORDER BY x.place""", *rules, ids, tx=tx, by_key=True) if ids else []
        return [_typed(r["rec"], r["typ"]) for r in rows]

    async def _records_of_group(self, tx: Tx, rules: tuple, limit: int | None, group_id: str, after_key: str | None) -> list[Record] | None:
        """``get_records_by_status`` of one record group: the group's records in id order, a page at a time (graph.records_page_by_group of
        graph_0044), each kept or not by the same rules, until ``limit`` are kept or the group ends. None when a page ends at an id
        the function refuses as a cursor (over 200 characters): the caller then runs its plain statement."""
        out: list[Record] = []
        after, page = after_key or "", 1000 if limit is None else min(1000, max(limit, 100))
        while True:
            rows = await self._lrows("""/* pipeshub:graph.get_records_by_status_in_group */ SELECT n.id, $1::text IS NOT NULL AND n.doc->>'orgId' = $2 AND n.doc->>'connectorId' = $3
                    AND (coalesce(cardinality($4::text[]), 0) = 0 OR n.doc->>$8::text = ANY($4::text[])) AND ($9::int = 0 OR (coalesce(n.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb) = ($9::int = 1))
                    AND ($5::text IS NULL OR n.doc->>'recordGroupId' = $5)
                    AND ($6::boolean IS NULL OR (coalesce(n.doc->'isPlaceholder', 'null'::jsonb) = 'true'::jsonb) = $6)
                    AND ($7::text[] IS NULL OR NOT coalesce(n.doc->>'indexingStatus', '') = ANY($7::text[])) AS keep
                FROM (SELECT p.node_id AS id, p.doc FROM graph.records_page_by_group($10, $11, $12) p) n
                ORDER BY n.id""", *rules, group_id, after, page, tx=tx)
            out += await self._listed_records(tx, rules, [r["id"] for r in rows if r["keep"]])
            if limit is not None and len(out) >= limit:
                return out[:limit]
            if len(rows) < page:
                return out
            after = rows[-1]["id"]
            if len(after) > 200:
                return None

    async def get_records_by_weburls(self, weburls: list[str], org_id: str, per_address: int = 2, transaction: str | None = None, *, include_deleted: bool = False) -> list[dict[str, Any]]:
        if not weburls or not org_id:
            return []
        org, urls = current_org_id(), _uniq(weburls)
        rows = await self._at_addresses("""/* pipeshub:graph.get_records_by_weburls */ WITH f AS MATERIALIZED (SELECT r.node_id AS id, r.doc
                FROM generate_series(1, cardinality($1::text[]), 1000) g(i) CROSS JOIN LATERAL graph.records_by_weburl(($1::text[])[g.i:g.i + 999]) r),
              q AS (SELECT id, "recordType", "connectorName", "webUrl", "isDependentNode" FROM (
                SELECT f.id, f.doc->>'recordType' AS "recordType", f.doc->>'connectorName' AS "connectorName", f.doc->>'webUrl' AS "webUrl",
                       coalesce((f.doc->>'isDependentNode')::boolean, false) AS "isDependentNode",
                       row_number() OVER (PARTITION BY f.doc->>'webUrl' ORDER BY coalesce((f.doc->>'isDependentNode')::boolean, false), f.id) AS rn
                FROM f WHERE f.doc->>'orgId' = $2
                  AND f.doc->>'recordType' <> 'LINK' AND NOT coalesce((f.doc->>'isPlaceholder')::boolean, false) AND ($4 OR coalesce((f.doc->>'isDeleted')::boolean, false) = false)) x
                WHERE rn <= $3)
            SELECT c.capped, q.* FROM (SELECT EXISTS (SELECT 1 FROM f GROUP BY f.doc->>'webUrl' HAVING count(*) >= 10000) AS capped) c LEFT JOIN q ON true""",
                                        (urls, org_id, per_address, include_deleted), PLAIN_BY_WEBURLS, (org, urls, org_id, per_address, include_deleted), transaction)
        return [{k: r[k] for k in ("id", "recordType", "connectorName", "webUrl", "isDependentNode")} for r in rows if r["id"] is not None]

    async def get_records_linking_to_weburls(self, weburls: list[str], org_id: str, connector_names: list[str], limit: int = 100, after: str | None = None,
                                             transaction: str | None = None) -> list[str]:
        if not weburls or not org_id or not connector_names:
            return []
        args = (current_org_id(), [u for u in weburls if isinstance(u, str)], org_id, list(connector_names), after, limit)
        # the holders are read by the probes of PLAIN_LINKING, for its reason
        rows = await self._at_addresses("""/* pipeshub:graph.get_records_linking_to_weburls */ WITH f AS MATERIALIZED (SELECT r.node_id AS id, r.doc FROM graph.records_by_weburl($2::text[]) r),
              q AS (SELECT DISTINCT h.id FROM f link CROSS JOIN (SELECT 'records'::text AS rec, 'nodeRelations'::text AS rel OFFSET 0) k
                CROSS JOIN LATERAL (SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = k.rel AND e.to_coll = 'records' AND e.to_id = link.id
                    AND e.doc->>'relationshipType' = 'PARENT_CHILD' AND e.from_coll = 'records' OFFSET 0) e
                CROSS JOIN LATERAL (SELECT h.id FROM graph.nodes h WHERE h.org_id = $1 AND h.coll = k.rec AND h.id = e.from_id
                    AND h.doc->>'orgId' = $3 AND coalesce((h.doc->>'isDeleted')::boolean, false) = false AND ($5::text IS NULL OR h.id > $5) OFFSET 0) h
                WHERE link.doc->>'orgId' = $3
                  AND link.doc->>'recordType' = 'LINK' AND link.doc->>'connectorName' = ANY($4::text[]) AND coalesce((link.doc->>'isDeleted')::boolean, false) = false
                ORDER BY h.id LIMIT $6)
            SELECT c.capped, q.id FROM (SELECT EXISTS (SELECT 1 FROM f GROUP BY f.doc->>'webUrl' HAVING count(*) >= 10000) AS capped) c LEFT JOIN q ON true
            ORDER BY q.id""", args, PLAIN_LINKING, args, transaction, keyed=True)
        return [r["id"] for r in rows if r["id"] is not None]

    async def get_issue_sites(self, org_id: str, connector_names: list[str], limit: int | None = None, transaction: str | None = None) -> list[str]:
        if not org_id or not connector_names:
            return []
        current_org_id()
        names = _uniq(connector_names)        # a null or empty name matched no ticket; the function refuses one
        if not names:
            return []
        rows = await self._lrows("/* pipeshub:graph.get_issue_sites */ SELECT site_url FROM graph.ticket_sites($1, $2::text[], $3)",
                                 org_id, names, limit, transaction=transaction)
        return [r["site_url"] for r in rows if r["site_url"]]

    async def find_duplicate_records(self, record_key: str, md5_checksum: str, org_id: str, record_type: str | None = None, size_in_bytes: int | None = None,
                                     transaction: str | None = None) -> list[dict]:
        """Live records of the org with the same md5 (any connector), other than ``record_key``."""
        org = current_org_id()
        try:
            ids = await self._md5_candidates(md5_checksum, transaction)
            if ids is not None and not ids:
                return []
            rows = await self._lrows("""/* pipeshub:graph.find_duplicate_records */ SELECT doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records'
                AND n.doc->>'md5Checksum' = $2 AND n.id <> $3 AND n.doc->>'orgId' = $4 AND coalesce((n.doc->>'isDeleted')::boolean, false) = false
                AND ($5::text IS NULL OR n.doc->>'recordType' = $5) AND ($6::bigint IS NULL OR (n.doc->>'sizeInBytes')::bigint = $6)
                __NARROW__""".replace("__NARROW__", "AND n.id = ANY($7::text[])" if ids is not None else ""),
                                    org, md5_checksum, record_key, org_id, record_type, size_in_bytes, *([ids] if ids is not None else []),
                                    transaction=transaction)
            return [_rec(r["doc"]) for r in rows]
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="find_duplicate_records")
            return []

    async def get_records_pending_duplicate_reconcile(self, due_before_ms: int, limit: int, transaction: str | None = None) -> list[dict]:
        """Under an org context that org's rows; under a system context (the recovery pass) every organisation's, each row carrying its ``orgId``."""
        current_or_system()
        out: list[dict] = []
        errors: list[tuple[str, Exception]] = []
        for org_id in await self._sweep_orgs():
            with self._sweep(org_id, errors):
                org = current_org_id()
                rows = await self._lrows("""/* pipeshub:graph.get_records_pending_duplicate_reconcile */ SELECT n.id AS "_key", n.doc->'duplicateReconcileAttempts' AS a,
                      n.doc->'duplicateReconcileDueAt' AS d FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records'
                      AND coalesce((n.doc->>'duplicateReconcilePending')::boolean, false) AND coalesce((n.doc->>'duplicateReconcileDueAt')::bigint, 0) < $2 AND coalesce((n.doc->>'isDeleted')::boolean, false) = false
                    ORDER BY n.id LIMIT $3""", org, due_before_ms, max(1, int(limit)), transaction=transaction)
                out += [{"_key": r["_key"], "orgId": org, "duplicateReconcileAttempts": json.loads(r["a"]) if r["a"] else None,
                         "duplicateReconcileDueAt": json.loads(r["d"]) if r["d"] else None} for r in rows]
        self._raise_failed(errors)
        return sorted(out, key=lambda r: r["_key"])[:max(1, int(limit))]

    async def find_file_by_name_in_parent(self, kb_id: str, file_name: str, mime_type: str, parent_folder_id: str | None = None,
                                          exclude_record_id: str | None = None, transaction: str | None = None) -> dict | None:
        """A live file of this name (case-insensitive) and mime type directly under a KB root (no hierarchy parent) or a folder."""
        org = current_org_id()
        try:
            if parent_folder_id is None:      # directly under the collection's root: no hierarchy parent
                rows = await self._lrows("""/* pipeshub:graph.find_file_by_name_in_root */ SELECT r.id, r.doc->>'recordName' AS name, coalesce(r.doc->>'mimeType', ty.doc->>'mimeType') AS mime
                    FROM graph.nodes r JOIN graph.edges e ON e.org_id = r.org_id AND e.coll = 'belongsTo' AND e.from_id = r.id AND e.to_id = $2
                    JOIN graph.nodes kb ON kb.org_id = e.org_id AND kb.coll = 'apps' AND kb.id = e.to_id AND kb.doc->>'type' = 'KB'
                    JOIN LATERAL (SELECT t.doc, t.coll AS tcoll FROM graph.edges e JOIN graph.nodes t ON t.org_id = e.org_id AND t.coll = e.to_coll AND t.id = e.to_id
    WHERE e.org_id = r.org_id AND e.coll = 'isOfType' AND e.from_coll = 'records' AND e.from_id = r.id LIMIT 1) ty ON true
                    WHERE r.org_id = $1 AND r.coll = 'records' AND coalesce((ty.doc->>'isFile')::boolean, false) AND coalesce((r.doc->>'isDeleted')::boolean, false) = false
                  AND lower(r.doc->>'recordName') = lower($3) AND coalesce(r.doc->>'mimeType', ty.doc->>'mimeType') = $4
                  AND ($5::text IS NULL OR r.id <> $5)
                      AND NOT EXISTS (SELECT 1 FROM graph.edges p WHERE p.org_id = r.org_id AND p.coll = 'nodeRelations' AND p.to_id = r.id AND p.from_coll = 'records'
                        AND p.doc->>'relationshipType' = 'PARENT_CHILD') LIMIT 1""",
                                        org, kb_id, file_name, str(mime_type or ""), exclude_record_id, transaction=transaction)
            else:
                rows = await self._lrows("""/* pipeshub:graph.find_file_by_name_in_folder */ SELECT r.id, r.doc->>'recordName' AS name, coalesce(r.doc->>'mimeType', ty.doc->>'mimeType') AS mime
                    FROM graph.nodes r JOIN graph.edges e ON e.org_id = r.org_id AND e.coll = 'nodeRelations' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')
                      AND e.from_coll = 'records' AND e.to_id = r.id AND e.from_id = $2 AND e.doc->>'relationshipType' = 'PARENT_CHILD'
                    JOIN LATERAL (SELECT t.doc, t.coll AS tcoll FROM graph.edges e JOIN graph.nodes t ON t.org_id = e.org_id AND t.coll = e.to_coll AND t.id = e.to_id
    WHERE e.org_id = r.org_id AND e.coll = 'isOfType' AND e.from_coll = 'records' AND e.from_id = r.id LIMIT 1) ty ON true
                    WHERE r.org_id = $1 AND r.coll = 'records' AND coalesce((ty.doc->>'isFile')::boolean, false) AND coalesce((r.doc->>'isDeleted')::boolean, false) = false
                  AND lower(r.doc->>'recordName') = lower($3) AND coalesce(r.doc->>'mimeType', ty.doc->>'mimeType') = $4
                  AND ($5::text IS NULL OR r.id <> $5) LIMIT 1""", org, parent_folder_id, file_name, str(mime_type or ""), exclude_record_id, transaction=transaction)
            return {"_key": rows[0]["id"], "name": rows[0]["name"], "mimeType": rows[0]["mime"]} if rows else None
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="find_file_by_name_in_parent")
            return None

    async def find_slack_burst_record_by_ts(self, connector_id: str, channel_id: str, ts: str, transaction: str | None = None) -> Record | None:
        """The Slack burst message record of a channel whose startTs <= ts <= endTs."""
        org = current_org_id()
        try:
            rows = await self._lrows("""/* pipeshub:graph.find_slack_burst_record_by_ts */ SELECT r.doc AS rec, m.doc AS typ FROM graph.nodes r
                JOIN graph.edges e ON e.org_id = r.org_id AND e.coll = 'isOfType' AND e.from_coll = 'records' AND e.from_id = r.id
                JOIN graph.nodes m ON m.org_id = e.org_id AND m.coll = 'messages' AND m.id = e.to_id
                WHERE r.org_id = $1 AND r.coll = 'records' AND r.doc->>'connectorId' = $2 AND r.doc->>'externalGroupId' = $3
                  AND m.doc->>'startTs' IS NOT NULL AND m.doc->>'endTs' IS NOT NULL AND m.doc->>'startTs' <= $4 AND m.doc->>'endTs' >= $4
                  AND m.doc->>'startTs' <> m.doc->>'endTs' LIMIT 1""", org, connector_id, channel_id, ts, transaction=transaction)
            return _typed(rows[0]["rec"], rows[0]["typ"]) if rows else None
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="find_slack_burst_record_by_ts")
            return None

    async def get_slack_message_records_in_span(self, connector_id: str, external_group_id: str, start_ms: int, end_ms: int,
                                                transaction: str | None = None) -> list[Record]:
        """The live MESSAGE records of a Slack channel or thread group whose span lies inside [start_ms, end_ms]."""
        org = current_org_id()
        try:
            rows = await self._lrows("""/* pipeshub:graph.get_slack_message_records_in_span */ SELECT r.doc FROM graph.nodes r
                WHERE r.org_id = $1 AND r.coll = 'records' AND r.doc->>'connectorId' = $2 AND r.doc->>'externalGroupId' = $3
                  AND r.doc->>'recordType' = 'MESSAGE' AND coalesce((r.doc->>'isDeleted')::boolean, false) = false
                  AND (r.doc->>'sourceCreatedAtTimestamp')::numeric >= $4 AND (r.doc->>'sourceLastModifiedTimestamp')::numeric <= $5
                ORDER BY (r.doc->>'sourceCreatedAtTimestamp')::numeric, r.id""",
                                     org, connector_id, external_group_id, start_ms, end_ms, transaction=transaction)
        except Exception as e:
            raise GraphQueryError("Could not list the Slack message records of a span") from e
        return [Record.from_arango_base_record(_rec(row["doc"])) for row in rows]

    async def get_related_node_field(self, node_id: str, edge_collection: str, target_collection: str, field_name: str, direction: str = "inbound",
                                     transaction: str | None = None) -> list[dict]:
        coll, key = node_id.split("/", 1) if "/" in node_id else ("", node_id)
        out = direction == "outbound"
        org = current_org_id()
        try:
            if out:
                rows = await self._lrows("""/* pipeshub:graph.get_related_node_field_out */ SELECT t.doc->$5::text AS v FROM graph.edges e
                    JOIN graph.nodes t ON t.org_id = e.org_id AND t.coll = e.to_coll AND t.id = e.to_id
                    WHERE e.org_id = $1 AND e.coll = $2 AND e.from_coll = $3 AND e.from_id = $4 AND t.coll = $6""",
                                        org, edge_collection, coll, key, field_name, target_collection, transaction=transaction)
            else:
                rows = await self._lrows("""/* pipeshub:graph.get_related_node_field_in */ SELECT t.doc->$5::text AS v FROM graph.edges e
                    JOIN graph.nodes t ON t.org_id = e.org_id AND t.coll = e.from_coll AND t.id = e.from_id
                    WHERE e.org_id = $1 AND e.coll = $2 AND e.to_coll = $3 AND e.to_id = $4 AND t.coll = $6""",
                                        org, edge_collection, coll, key, field_name, target_collection, transaction=transaction)
            return [json.loads(r["v"]) if isinstance(r["v"], str) else r["v"] for r in rows]
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_related_node_field")
            return []

    async def get_edges_from_node_with_target_name(self, node_id: str, edge_collection: str, transaction: str | None = None, *,
                                                   raise_on_error: bool = False) -> list[dict]:
        coll, key = node_id.split("/", 1) if "/" in node_id else ("records", node_id)
        colls = _LINK_COLLS if edge_collection == CollectionNames.NODE_RELATIONS.value else [edge_collection]
        org = current_org_id()
        try:
            rows = await self._lrows("""/* pipeshub:graph.get_edges_from_node_with_target_name */ SELECT e.doc, e.to_coll, e.to_id,
                  coalesce(t.doc->>'name', t.doc->>'departmentName', t.doc->>'recordName', t.doc->>'groupName', e.to_id) AS name
                FROM graph.edges e LEFT JOIN graph.nodes t ON t.org_id = e.org_id AND t.coll = e.to_coll AND t.id = e.to_id
                WHERE e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.from_coll = $3 AND e.from_id = $4""", org, colls, coll, key, transaction=transaction)
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_edges_from_node_with_target_name")
            return []
        return [{**_doc(r["doc"]), "_from": node_id, "_to": f"{r['to_coll']}/{r['to_id']}", "name": r["name"]} for r in rows]

    async def get_child_record_ids_by_relation_type(self, record_id: str, relation_type: str, transaction: str | None = None,
                                                    limit: int | None = None) -> list[dict[str, Any]]:
        """Records with an edge TO this record of the given relation type (hierarchy or link), with the edge's foreign-key metadata; at most ``limit`` (all when None)."""
        org = current_org_id()
        try:
            rows = await self._lrows("""/* pipeshub:graph.get_child_record_ids_by_relation_type */ SELECT e.from_id AS rid, e.doc FROM graph.edges e
                WHERE e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.to_coll = 'records' AND e.to_id = $3 AND e.from_coll = 'records'
                  AND e.doc->>'relationshipType' = $4 LIMIT $5""", org, _LINK_COLLS, record_id, relation_type, limit, transaction=transaction)
            return [{"record_id": r["rid"], "childTable": _doc(r["doc"]).get("childTableName") or "", "sourceColumn": _doc(r["doc"]).get("sourceColumn") or "",
                     "targetColumn": _doc(r["doc"]).get("targetColumn") or ""} for r in rows]
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_child_record_ids_by_relation_type", record_id=record_id)
            return []

    async def get_parent_record_ids_by_relation_type(self, record_id: str, relation_type: str, transaction: str | None = None,
                                                     limit: int | None = None) -> list[dict[str, Any]]:
        org = current_org_id()
        try:
            rows = await self._lrows("""/* pipeshub:graph.get_parent_record_ids_by_relation_type */ SELECT e.to_id AS rid, e.doc FROM graph.edges e
                WHERE e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.from_coll = 'records' AND e.from_id = $3 AND e.to_coll = 'records'
                  AND e.doc->>'relationshipType' = $4 LIMIT $5""", org, _LINK_COLLS, record_id, relation_type, limit, transaction=transaction)
            return [{"record_id": r["rid"], "parentTable": _doc(r["doc"]).get("parentTableName") or "", "sourceColumn": _doc(r["doc"]).get("sourceColumn") or "",
                     "targetColumn": _doc(r["doc"]).get("targetColumn") or ""} for r in rows]
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_parent_record_ids_by_relation_type", record_id=record_id)
            return []

    async def get_node_relations_batch(self, record_ids: list[str], relation_types: list[str], transaction: str | None = None,
                                       limit_per_direction: int | None = None) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """Both edge directions of every record in one statement (the interface's default reads once per record, type and direction)."""
        out: dict[str, dict[str, list[dict[str, Any]]]] = {rid: {"parents": [], "children": []} for rid in record_ids}
        if not record_ids or not relation_types:
            return out
        org = current_org_id()
        try:
            rows = await self._lrows("""/* pipeshub:graph.get_node_relations_batch */ SELECT a.anchor, x.outgoing, x.other, x.doc FROM unnest($2::text[]) a(anchor)
                CROSS JOIN LATERAL (
                  (SELECT true AS outgoing, e.to_id AS other, e.doc FROM graph.edges e WHERE e.org_id = $1 AND e.coll IN ('nodeRelations', 'recordLinks')
                     AND e.from_coll = 'records' AND e.from_id = a.anchor AND e.to_coll = 'records' AND e.doc->>'relationshipType' = ANY($3::text[]) LIMIT $4)
                  UNION ALL
                  (SELECT false, e.from_id, e.doc FROM graph.edges e WHERE e.org_id = $1 AND e.coll IN ('nodeRelations', 'recordLinks')
                     AND e.to_coll = 'records' AND e.to_id = a.anchor AND e.from_coll = 'records' AND e.doc->>'relationshipType' = ANY($3::text[]) LIMIT $4)) x""",
                                     org, list(out), list(relation_types), limit_per_direction, transaction=transaction)
        except Exception as e:
            # No per-record fallback: when the pool or the database is short, hundreds of single reads only make it worse.
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="get_node_relations_batch")
            return out
        for r in rows:
            d = _doc(r["doc"])
            table = "parentTable" if r["outgoing"] else "childTable"
            out[r["anchor"]]["parents" if r["outgoing"] else "children"].append({
                "record_id": r["other"], "relationType": d.get("relationshipType"), table: d.get(f"{table}Name") or "",
                "sourceColumn": d.get("sourceColumn") or "", "targetColumn": d.get("targetColumn") or "",
                "confidenceScore": d.get("confidenceScore") or "", "isHumanApproved": d.get("isHumanApproved") or False,
                "reasoning": d.get("reasoning") or "", "subCategory": d.get("subCategory") or "",
                "relationDescription": d.get("relationDescription") or ""})
        return out

    async def get_address_links_batch(self, record_ids: list[str], org_id: str, limit_per_record: int | None = None,
                                      transaction: str | None = None) -> dict[str, dict[str, list[str]]]:
        """Per record: the live records that link to it (``mentioned_in``) and that it links to (``links_to``) by URL or key, ids sorted."""
        if not record_ids or not org_id:
            return {}
        anchors = _uniq(record_ids)
        rows = await self._lrows("""/* pipeshub:graph.get_address_links_batch */ SELECT a.anchor, x.dir, x.other FROM unnest($2::text[]) a(anchor)
            JOIN LATERAL (
              SELECT 'in' AS dir, e.from_id AS other FROM graph.edges e WHERE e.org_id = $1 AND (e.coll = 'recordLinks' OR (e.coll = 'nodeRelations' AND e.ekey <> '')) AND e.to_coll = 'records' AND e.to_id = a.anchor AND e.from_coll = 'records'
                AND e.doc->>'matchedBy' IN ('url', 'key')
              UNION ALL
              SELECT 'out', e.to_id FROM graph.edges e WHERE e.org_id = $1 AND (e.coll = 'recordLinks' OR (e.coll = 'nodeRelations' AND e.ekey <> '')) AND e.from_coll = 'records' AND e.from_id = a.anchor AND e.to_coll = 'records'
                AND e.doc->>'matchedBy' IN ('url', 'key')) x ON true
            JOIN graph.nodes n ON n.org_id = $1 AND n.coll = 'records' AND n.id = x.other AND n.doc->>'orgId' = $3 AND coalesce((n.doc->>'isDeleted')::boolean, false) = false""",
                                current_org_id(), anchors, org_id, transaction=transaction)
        out = {a: {"mentioned_in": set(), "links_to": set()} for a in anchors}
        for r in rows:
            out[r["anchor"]]["mentioned_in" if r["dir"] == "in" else "links_to"].add(r["other"])
        return {a: {k: sorted(v)[:limit_per_record] if limit_per_record is not None else sorted(v) for k, v in d.items()} for a, d in out.items()}

    async def get_linked_records(self, record_id: str, org_id: str, user_key: str, relation_types: list[str], limit: int = 10,
                                 transaction: str | None = None, *, created_at: dict[str, int | None] | None = None,
                                 updated_at: dict[str, int | None] | None = None) -> list[dict[str, Any]]:
        """Cross-reference neighbours of a record the user may access: the first 500 are listed (by id), then filtered by the access check, then cut to
        ``limit``, as the Neo4j provider does (a record with more than 500 cross-references is read in part). ``created_at`` / ``updated_at``: bounds on each
        neighbour's date as the knowledge hub listing dates it (``_LINKED_DATED_SQL``, ``listing_ts``), in the read, before the cut. Two records that link
        each other both ways (an issue and its project) give one row per neighbour and relation type."""
        org = current_org_id()
        # Every bound is a parameter of one fixed statement (``_LINKED_DATED_SQL``); a missing one is NULL, which bounds nothing.
        date_args = None if not any((w or {}).get(k) is not None for w in (created_at, updated_at) for k in ("gte", "lte")) else [
            None if (w or {}).get(k) is None else int(w[k]) for w in (created_at, updated_at) for k in ("gte", "lte")]
        try:
            if date_args is None:
                rows = await self._lrows("""/* pipeshub:graph.get_linked_records */ SELECT DISTINCT ON (v.id, x.rt) v.id, v.doc, x.rt,
                  EXISTS (SELECT 1 FROM graph.edges c WHERE c.org_id = v.org_id AND c.coll = 'nodeRelations' AND c.from_coll = 'records' AND c.from_id = v.id
                          AND c.to_coll = 'records' AND c.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')) AS has_children
                FROM graph.nodes s JOIN LATERAL (
                  SELECT e.to_id AS other, e.doc->>'relationshipType' AS rt FROM graph.edges e WHERE e.org_id = s.org_id AND (e.coll = 'recordLinks' OR (e.coll = 'nodeRelations' AND e.ekey <> '')) AND e.from_coll = 'records'
                    AND e.from_id = s.id AND e.to_coll = 'records' AND e.doc->>'relationshipType' = ANY($4::text[])
                  UNION ALL
                  SELECT e.from_id, e.doc->>'relationshipType' FROM graph.edges e WHERE e.org_id = s.org_id AND (e.coll = 'recordLinks' OR (e.coll = 'nodeRelations' AND e.ekey <> '')) AND e.to_coll = 'records'
                    AND e.to_id = s.id AND e.from_coll = 'records' AND e.doc->>'relationshipType' = ANY($4::text[])) x ON true
                JOIN graph.nodes v ON v.org_id = s.org_id AND v.coll = 'records' AND v.id = x.other AND v.doc->>'orgId' = $3 AND coalesce((v.doc->>'isDeleted')::boolean, false) = false
                WHERE s.org_id = $1 AND s.coll = 'records' AND s.id = $2 AND s.doc->>'orgId' = $3 ORDER BY v.id, x.rt LIMIT 500""",
                                         org, record_id, org_id, list(relation_types), transaction=transaction)
            else:
                rows = await self._lrows(_LINKED_DATED_SQL, org, record_id, org_id, list(relation_types), *date_args, transaction=transaction)
            items = []
            for r in rows:
                d = _doc(r["doc"])
                items.append({"id": r["id"], "name": d.get("recordName"), "recordType": d.get("recordType"), "connectorName": d.get("connectorName"),
                              "connectorId": d.get("connectorId"), "webUrl": shown_weburl(d), "relationshipType": r["rt"], "hasChildren": bool(r["has_children"]),
                              "indexingStatus": d.get("indexingStatus"), "userRole": None})
            if not items:
                return []
            allowed = (await self.check_access(user_key, org_id, node_ids=[i["id"] for i in items], transaction=transaction)).node_ids
            return [i for i in items if i["id"] in allowed][:limit]
        except PermissionVerificationUnavailableError:
            raise
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="get_linked_records")
            return []

    async def get_record_parent_adjacency(self, record_ids: list[str], org_id: str, *, max_depth: int = 20, transaction: str | None = None) -> dict[str, Any]:
        """Upward parent adjacency for location trails: the records, their hierarchy ancestors, and the groups and apps over them."""
        if not record_ids:
            return {"nodes": {}, "parents": {}}
        depth = max(1, min(int(max_depth), 20))
        org = current_org_id()
        try:
            closure = """/* pipeshub:graph.get_record_parent_adjacency_closure */ WITH RECURSIVE
                anc(id, d) AS (SELECT r.id, 0 FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = ANY($2::text[]) AND r.doc->>'orgId' = $3
                  UNION SELECT p.id, anc.d + 1 FROM anc JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'nodeRelations' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.to_coll = 'records' AND e.to_id = anc.id AND e.from_coll = 'records'
                  JOIN graph.nodes p ON p.org_id = $1 AND p.coll = 'records' AND p.id = e.from_id AND p.doc->>'orgId' = $3 WHERE anc.d < $4),
                up(id, d) AS (SELECT id, 0 FROM anc
                  UNION SELECT e.to_id, up.d + 1 FROM up JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'belongsTo' AND e.from_id = up.id WHERE up.d < $4)
                SELECT DISTINCT up.id FROM up LEFT JOIN graph.nodes g ON g.org_id = $1 AND g.coll = 'recordGroups' AND g.id = up.id
                  LEFT JOIN graph.nodes a ON a.org_id = $1 AND a.coll = 'apps' AND a.id = up.id
                WHERE up.d = 0 OR (g.id IS NOT NULL AND g.doc->>'orgId' = $3) OR a.id IS NOT NULL
                UNION SELECT r.doc->>'connectorId' FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = ANY($2::text[])
                  AND r.doc->>'orgId' = $3 AND r.doc->>'connectorId' IS NOT NULL"""
            # Planned each time (no generic_plan): one plan for any org reads every group and belongsTo edge of a large org.
            rows = await self._q(lambda tx: tx.fetch(closure, org, list(record_ids), org_id, depth), transaction)
            keys = [r["id"] for r in rows]
            keys += [k for k in record_ids if k not in set(keys)]
            det = await self._lrows("""/* pipeshub:graph.get_record_parent_adjacency_detail */ SELECT k.id,
                  CASE WHEN rec.id IS NOT NULL THEN 'record' WHEN rg.id IS NOT NULL THEN 'recordGroup' ELSE 'app' END AS type,
                  CASE WHEN rec.id IS NOT NULL THEN coalesce(rec.doc->>'recordName', rec.doc->>'name', rec.doc->>'title', rec.id)
                       WHEN rg.id IS NOT NULL THEN coalesce(rg.doc->>'groupName', rg.doc->>'name', rg.id)
                       ELSE coalesce(app.doc->>'name', app.doc->>'appName', app.id) END AS name,
                  CASE WHEN rec.id IS NULL AND rg.id IS NOT NULL THEN rg.doc->>'groupType' END AS group_type,
                  CASE WHEN rec.id IS NOT NULL THEN rec.doc->>'connectorId' END AS connector_id,
                  coalesce((SELECT jsonb_agg(DISTINCT jsonb_build_object('parent_id', e.from_id, 'parent_type', 'record', 'via', 'nodeRelations'))
                    FROM graph.edges e JOIN graph.nodes p ON p.org_id = $1 AND p.coll = 'records' AND p.id = e.from_id AND p.doc->>'orgId' = $3
                    WHERE rec.id IS NOT NULL AND e.org_id = $1 AND e.coll = 'nodeRelations' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.to_coll = 'records' AND e.to_id = rec.id AND e.from_coll = 'records'), '[]'::jsonb) AS rr,
                  coalesce((SELECT jsonb_agg(DISTINCT jsonb_build_object('parent_id', b.to_id, 'parent_type', CASE b.to_coll WHEN 'apps' THEN 'app' ELSE 'recordGroup' END, 'via', 'belongsTo'))
                    FROM graph.edges b LEFT JOIN graph.nodes pn ON pn.org_id = $1 AND pn.coll = b.to_coll AND pn.id = b.to_id
                    WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_id = k.id AND b.from_coll = coalesce(CASE WHEN rec.id IS NOT NULL THEN 'records' WHEN rg.id IS NOT NULL THEN 'recordGroups' END, 'apps')
                      AND ((b.to_coll = 'recordGroups' AND pn.doc->>'orgId' = $3) OR (b.to_coll = 'apps' AND (pn.doc->>'orgId' IS NULL OR pn.doc->>'orgId' = $3)))), '[]'::jsonb) AS bt
                FROM unnest($2::text[]) k(id)
                LEFT JOIN graph.nodes rec ON rec.org_id = $1 AND rec.coll = 'records' AND rec.id = k.id AND rec.doc->>'orgId' = $3
                LEFT JOIN graph.nodes rg ON rg.org_id = $1 AND rg.coll = 'recordGroups' AND rg.id = k.id AND rg.doc->>'orgId' = $3
                LEFT JOIN graph.nodes app ON app.org_id = $1 AND app.coll = 'apps' AND app.id = k.id AND (app.doc->>'orgId' IS NULL OR app.doc->>'orgId' = $3)
                WHERE rec.id IS NOT NULL OR rg.id IS NOT NULL OR app.id IS NOT NULL""", org, keys, org_id, transaction=transaction)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_record_parent_adjacency")
            return {"nodes": {}, "parents": {}}
        nodes: dict[str, Any] = {}
        parents: dict[str, Any] = {}
        for r in det:
            nodes[r["id"]] = {"id": r["id"], "type": r["type"], "name": r["name"] or r["id"],
                              **({"groupType": r["group_type"]} if r["group_type"] else {}),
                              **({"connectorId": r["connector_id"]} if r["connector_id"] else {})}
            parents[r["id"]] = [*_doc_list(r["rr"]), *_doc_list(r["bt"])]
        return {"nodes": nodes, "parents": parents}

    async def _permitted(self, user_key: str, org_id: str, ids: list[str], transaction: str | None) -> set[str]:
        out: set[str] = set()
        for i in range(0, len(ids), 5000):
            out |= set((await self.check_access(user_key, org_id, node_ids=ids[i:i + 5000], transaction=transaction)).node_ids)
        return out

    async def _records_page(self, ids: list[str], transaction: str | None) -> list[Record]:
        """The typed records of ``ids``, in that order."""
        if not ids:
            return []
        rows = await self._lrows("""/* pipeshub:graph.records_page */ SELECT r.id, r.doc AS rec, ty.doc AS typ FROM graph.nodes r LEFT JOIN LATERAL (SELECT t.doc, t.coll AS tcoll FROM graph.edges e JOIN graph.nodes t ON t.org_id = e.org_id AND t.coll = e.to_coll AND t.id = e.to_id
    WHERE e.org_id = r.org_id AND e.coll = 'isOfType' AND e.from_coll = 'records' AND e.from_id = r.id LIMIT 1) ty ON true
            WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = ANY($2::text[])""", current_org_id(), ids, transaction=transaction)
        by_id = {r["id"]: r for r in rows}
        return [_typed(by_id[i]["rec"], by_id[i]["typ"]) for i in ids if i in by_id]

    async def _page_ids(self, sql: str, args: tuple, user_key: str | None, org_id: str, limit: int | None, offset: int, transaction: str | None,
                        kg: tuple[str, Callable[[Tx, int, int | None], Awaitable[list[str]]]] | None = None) -> list[str]:
        """``sql`` (a literal ending in ``OFFSET $n LIMIT $m``) selects the candidate ids in id order; without a user the page is cut in SQL, with one the
        whole candidate list is read, the user's access applied, then the page cut. ``kg``: (what, read) the same ids from the typed graph, the walk's when it does not answer."""
        async def walk(tx: Tx, off: int, lim: int | None) -> list[str]:
            return [r["id"] for r in await tx.fetch(sql, *args, off, lim)]

        async def ids_at(off: int, lim: int | None) -> list[str]:
            if kg is not None:
                got = await kg_hier.answer(self, kg[0], transaction, lambda tx: kg[1](tx, off, lim), walk=lambda tx: walk(tx, off, lim))
                if got is not None:
                    return got
            return [r["id"] for r in await self._lrows(sql, *args, off, lim, transaction=transaction)]
        if not user_key:
            return await ids_at(offset if limit is not None else 0, limit)
        ids = await ids_at(0, None)
        allowed = await self._permitted(user_key, org_id, ids, transaction)
        ids = [i for i in ids if i in allowed]
        return ids[offset:offset + limit] if limit is not None else ids

    async def get_records_by_parent_record(self, parent_record_id: str, connector_id: str, org_id: str, depth: int, user_key: str | None = None,
                                           limit: int | None = None, offset: int = 0, transaction: str | None = None, status_filters: list[str] | None = None,
                                           after_key: str | None = None, exclude_statuses: list[str] | None = None) -> list[Record]:
        """The parent record (depth 0) and its hierarchy descendants down to ``depth`` (-1: unlimited), the user's readable ones, in id order."""
        org = current_org_id()
        try:
            if depth < -1:
                raise ValueError(f"Depth must be >= -1 (where -1 means unlimited). Got: {depth}")
            sql = """/* pipeshub:graph.get_records_by_parent_record */ WITH RECURSIVE w(id, d) AS (
                  SELECT s.id, 0 FROM graph.nodes s WHERE s.org_id = $1 AND s.coll = 'records' AND s.id = $2
                  UNION SELECT e.to_id, w.d + 1 FROM w JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'nodeRelations' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.from_coll = 'records' AND e.from_id = w.id AND e.to_coll = 'records'
                  WHERE w.d < $3)
                SELECT DISTINCT r.id FROM w JOIN graph.nodes r ON r.org_id = $1 AND r.coll = 'records' AND r.id = w.id
                WHERE r.doc->>'connectorId' = $4 AND (r.doc->>'orgId' = $5 OR r.doc->>'orgId' IS NULL) AND coalesce((r.doc->>'isDeleted')::boolean, false) = false AND ($6::text[] IS NULL OR r.doc->>'indexingStatus' = ANY($6::text[])) AND ($7::text[] IS NULL OR NOT coalesce(r.doc->>'indexingStatus', '') = ANY($7::text[])) AND ($8::text IS NULL OR r.id > $8) ORDER BY r.id OFFSET $9 LIMIT $10"""
            bound = 100 if depth == -1 else depth
            ids = await self._page_ids(sql, (org, parent_record_id, bound, connector_id, org_id, status_filters or None, exclude_statuses or None, after_key), user_key, org_id,
                                       limit, offset, transaction,
                                       kg=("by_parent", lambda tx, off, lim: kg_hier.below(tx, org, parent_record_id, connector_id, org_id, bound, status_filters or None,
                                                                                           exclude_statuses or None, after_key, off, lim)))
            return await self._records_page(ids, transaction)
        except PermissionVerificationUnavailableError:
            raise
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_records_by_parent_record")
            return []

    async def get_records_by_record_group(self, record_group_id: str, connector_id: str, org_id: str, depth: int, user_key: str | None = None,
                                          limit: int | None = None, offset: int = 0, transaction: str | None = None, status_filters: list[str] | None = None,
                                          after_key: str | None = None, exclude_statuses: list[str] | None = None, *,
                                          raise_on_error: bool = False) -> list[Record]:
        """The file records of a record group and of its nested groups down to ``depth`` (-1: unlimited) the user may read, in id order."""
        org = current_org_id()
        try:
            if depth < -1:
                raise ValueError(f"Depth must be >= -1 (where -1 means unlimited). Got: {depth}")
            bound = 100 if depth == -1 else depth
            nest_sql = """/* pipeshub:graph.record_group_nested */ WITH RECURSIVE nest(id, d) AS (
                  SELECT g.id, 0 FROM graph.nodes g WHERE g.org_id = $1 AND g.coll = 'recordGroups' AND g.id = $2 AND g.doc->>'orgId' = $3
                  UNION SELECT c.id, nest.d + 1 FROM nest CROSS JOIN (SELECT 'recordGroups'::text AS rg OFFSET 0) t CROSS JOIN LATERAL (SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1
                    AND e.coll = 'belongsTo' AND e.from_coll = 'recordGroups' AND e.to_coll = t.rg AND e.to_id = nest.id OFFSET 0) e JOIN graph.nodes c ON c.org_id = $1 AND c.coll = 'recordGroups' AND c.id = e.from_id
                    AND (c.doc->>'orgId' = $3 OR c.doc->>'orgId' IS NULL) WHERE nest.d < $4)
                SELECT DISTINCT id FROM nest"""

            async def walk_nest(tx: Tx) -> list[str]:
                return sorted(r["id"] for r in await tx.fetch(nest_sql, org, record_group_id, org_id, bound))
            nested = await kg_hier.answer(self, "by_group_nest", transaction, lambda tx: kg_hier.nested_groups(tx, org, record_group_id, connector_id, org_id, bound),
                                          walk=walk_nest, shape=lambda got: sorted(i for _, i in got))
            sk_of = {i: sk for sk, i in nested or []}
            groups = [i for _, i in nested] if nested is not None else [r["id"] for r in await self._lrows(nest_sql, org, record_group_id, org_id, bound, transaction=transaction)]
            if groups and user_key:
                allowed = await self._permitted(user_key, org_id, groups, transaction)
                groups = [g for g in groups if g in allowed]
            if not groups:
                return []
            # candidates, then only those reachable from a root (a candidate no other candidate is the hierarchy parent of): a record on a belongsTo cycle
            # with no root, or deeper than the reindex depth below one, is not returned, as in the Neo4j provider
            sql = """/* pipeshub:graph.get_records_by_record_group */ WITH RECURSIVE cand AS (
                  SELECT DISTINCT r.id FROM graph.edges b JOIN graph.nodes r ON r.org_id = b.org_id AND r.coll = 'records' AND r.id = b.from_id
                JOIN LATERAL (SELECT t.doc, t.coll AS tcoll FROM graph.edges e JOIN graph.nodes t ON t.org_id = e.org_id AND t.coll = e.to_coll AND t.id = e.to_id
    WHERE e.org_id = r.org_id AND e.coll = 'isOfType' AND e.from_coll = 'records' AND e.from_id = r.id LIMIT 1) ty ON true
                WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'records' AND b.to_coll = 'recordGroups' AND b.to_id = ANY($2::text[])
                  AND r.doc->>'connectorId' = $3 AND (r.doc->>'orgId' = $4 OR r.doc->>'orgId' IS NULL) AND coalesce((r.doc->>'isDeleted')::boolean, false) = false AND ($5::text[] IS NULL OR r.doc->>'indexingStatus' = ANY($5::text[])) AND ($6::text[] IS NULL OR NOT coalesce(r.doc->>'indexingStatus', '') = ANY($6::text[])) AND ($7::text IS NULL OR r.id > $7)
                  AND (ty.tcoll <> 'files' OR ty.doc->>'isFile' = 'true')),
                reach(id, d) AS (
                  SELECT c.id, 0 FROM cand c WHERE NOT EXISTS (SELECT 1 FROM graph.edges p WHERE p.org_id = $1 AND p.coll = 'nodeRelations' AND p.from_coll = 'records'
                    AND p.to_coll = 'records' AND p.to_id = c.id AND p.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND p.from_id IN (SELECT id FROM cand))
                  UNION
                  SELECT e.to_id, reach.d + 1 FROM reach JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'nodeRelations' AND e.from_coll = 'records' AND e.from_id = reach.id
                    AND e.to_coll = 'records' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.to_id IN (SELECT id FROM cand) WHERE reach.d < 100)
                SELECT DISTINCT id FROM reach ORDER BY id OFFSET $8 LIMIT $9"""
            kg = ("by_group", lambda tx, off, lim: kg_hier.group_records(tx, org, [sk_of[g] for g in groups], connector_id, org_id, status_filters or None, exclude_statuses or None,
                                                                    after_key, off, lim)) if nested is not None else None
            ids = await self._page_ids(sql, (org, groups, connector_id, org_id, status_filters or None, exclude_statuses or None, after_key), user_key, org_id, limit, offset, transaction,
                                       kg=kg)
            return await self._records_page(ids, transaction)
        except PermissionVerificationUnavailableError:
            raise
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_records_by_record_group")
            return []

    async def sample_record_ids_in_group(self, record_group_id: str, connector_id: str, org_id: str, record_type: str, limit: int) -> list[str]:
        """Seeks the group's belongsTo edges and stops at ``limit``, where ``get_records_by_record_group`` builds the whole group first. Raises
        on a failed read."""
        # The edges drive (the lateral's OFFSET 0 keeps it a per-edge lookup): read from the org's records instead, the plan walks every record of
        # the org until five of them happen to be in this group. The group is a range of one id in its index's order and a record one of the
        # primary key's: with no statistics each was read by another index of the org, every record of it for each edge, past the statement's limit.
        sql = """/* pipeshub:graph.sample_record_ids_in_group */ SELECT b.from_id AS id FROM graph.edges b
            CROSS JOIN LATERAL (SELECT 1 FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records' AND r.id >= b.from_id AND r.id <= b.from_id
              AND r.doc->>'connectorId' = $3 AND (r.doc->>'orgId' = $4 OR r.doc->>'orgId' IS NULL) AND coalesce((r.doc->>'isDeleted')::boolean, false) = false
              AND r.doc->>'recordType' = $5 ORDER BY r.coll, r.id OFFSET 0) r
            WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.to_id >= $2 AND b.to_id <= $2 AND b.to_coll = 'recordGroups' AND b.from_coll = 'records'
            ORDER BY b.to_id LIMIT $6"""
        rows = await self._lrows(sql, current_org_id(), record_group_id, connector_id, org_id, record_type, limit, by_key=True)
        return [r["id"] for r in rows]

    async def link_record_to_group(self, record_id: str, record_group_id: str | None, *, inherit: bool | None, leaving_group_id: str | None = None,
                                   browse_root: bool | None = None, transaction: str | None = None) -> int:
        """Take a record out of ``leaving_group_id``, then put it in ``record_group_id``, in one transaction (a record that left its group never
        keeps the inherit edge to it). Returns the inherit edges removed. ``inherit`` None leaves that edge alone; ``browse_root`` True hangs the
        record off the group in the hierarchy, False removes that edge, None leaves it."""
        if not (leaving_group_id or record_group_id):
            return 0
        org = current_org_id()
        now = get_epoch_timestamp_in_ms()
        stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
        browse = {"relationshipType": "PARENT_CHILD", **stamps}
        if record_group_id:      # the edges it will write, checked before the first statement
            self._validator.validate_edge("belongsTo", stamps)
            if inherit:
                self._validator.validate_edge("inheritPermissions", stamps)
            if browse_root:
                self._validator.validate_edge("nodeRelations", browse)
        props = _j(stamps)

        async def link(tx: Tx, coll: str) -> None:
            await tx.execute("""/* pipeshub:graph.link_record_to_group_edge */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                SELECT $1, $2, 'records', r.id, 'recordGroups', g.id, '', $5::jsonb FROM graph.nodes r, graph.nodes g
                WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = $3 AND g.org_id = $1 AND g.coll = 'recordGroups' AND g.id = $4
                ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = EXCLUDED.doc""", org, coll, record_id, record_group_id, props)

        async def joined(tx: Tx) -> int:
            # One statement where no group is left: its writes are rows of different collections or directions, so its parts cannot meet. $6 and $7 pick
            # the inherit and browse parts; a part not picked matches no row.
            edge = "link" if inherit else "unlink" if inherit is not None else "keep"
            root = "root" if browse_root else "unroot" if browse_root is False else "keep"
            return int(await tx.fetchval("""/* pipeshub:graph.link_record_to_group_joined */ WITH
                b AS (INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                  SELECT $1, 'belongsTo', 'records', r.id, 'recordGroups', g.id, '', $4::jsonb FROM graph.nodes r, graph.nodes g
                  WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = $2 AND g.org_id = $1 AND g.coll = 'recordGroups' AND g.id = $3
                  ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = EXCLUDED.doc RETURNING 1),
                i AS (INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                  SELECT $1, 'inheritPermissions', 'records', r.id, 'recordGroups', g.id, '', $4::jsonb FROM graph.nodes r, graph.nodes g
                  WHERE $6::text = 'link' AND r.org_id = $1 AND r.coll = 'records' AND r.id = $2 AND g.org_id = $1 AND g.coll = 'recordGroups' AND g.id = $3
                  ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = EXCLUDED.doc RETURNING 1),
                u AS (DELETE FROM graph.edges WHERE $6::text = 'unlink' AND org_id = $1 AND coll = 'inheritPermissions' AND from_coll = 'records' AND from_id = $2
                  AND to_coll = 'recordGroups' AND to_id = $3 RETURNING 1),
                t AS (INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                  SELECT $1, 'nodeRelations', 'recordGroups', g.id, 'records', r.id, '', $5::jsonb FROM graph.nodes r, graph.nodes g
                  WHERE $7::text = 'root' AND r.org_id = $1 AND r.coll = 'records' AND r.id = $2 AND g.org_id = $1 AND g.coll = 'recordGroups' AND g.id = $3
                  ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = EXCLUDED.doc RETURNING 1),
                x AS (DELETE FROM graph.edges e WHERE $7::text = 'unroot' AND e.org_id = $1 AND e.coll = 'nodeRelations'
                  AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT') AND e.from_coll = 'recordGroups' AND e.from_id = $3 AND e.to_coll = 'records'
                  AND e.to_id = $2 RETURNING 1)
                SELECT (SELECT count(*) FROM u)""", org, record_id, record_group_id, props, _j(browse), edge, root))

        async def go(tx: Tx) -> int:
            removed = 0
            if record_group_id and not leaving_group_id:
                return await joined(tx)
            if leaving_group_id:
                removed = await tx.fetchval("""/* pipeshub:graph.link_record_to_group_leave */ WITH d AS (DELETE FROM graph.edges WHERE org_id = $1
                    AND coll IN ('belongsTo', 'inheritPermissions') AND from_coll = 'records' AND from_id = $2 AND to_coll = 'recordGroups' AND to_id = $3
                    RETURNING coll) SELECT count(*) FILTER (WHERE coll = 'inheritPermissions') FROM d""", org, record_id, leaving_group_id)
                await tx.execute("""/* pipeshub:graph.link_record_to_group_leave_parent */ DELETE FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')
                    AND e.from_coll = 'recordGroups' AND e.from_id = $2 AND e.to_coll = 'records' AND e.to_id = $3""", org, leaving_group_id, record_id)
            if record_group_id:
                await link(tx, "belongsTo")
                if inherit:
                    await link(tx, "inheritPermissions")
                elif inherit is not None:
                    removed += await tx.fetchval("""/* pipeshub:graph.link_record_to_group_unlink */ WITH d AS (DELETE FROM graph.edges WHERE org_id = $1
                        AND coll = 'inheritPermissions' AND from_coll = 'records' AND from_id = $2 AND to_coll = 'recordGroups' AND to_id = $3 RETURNING 1)
                        SELECT count(*) FROM d""", org, record_id, record_group_id)
                if browse_root:
                    await tx.execute("""/* pipeshub:graph.link_record_to_group_browse_root */ INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                        SELECT $1, 'nodeRelations', 'recordGroups', g.id, 'records', r.id, '', $4::jsonb FROM graph.nodes r, graph.nodes g
                        WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = $2 AND g.org_id = $1 AND g.coll = 'recordGroups' AND g.id = $3
                        ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = EXCLUDED.doc""", org, record_id, record_group_id,
                                     _j(browse))
                elif browse_root is False:
                    await tx.execute("""/* pipeshub:graph.link_record_to_group_unroot */ DELETE FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'nodeRelations' AND e.doc->>'relationshipType' IN ('PARENT_CHILD', 'ATTACHMENT')
                        AND e.from_coll = 'recordGroups' AND e.from_id = $3 AND e.to_coll = 'records' AND e.to_id = $2""", org, record_id, record_group_id)
            return removed
        return await self._q(go, transaction, write=True)

    async def batch_upsert_people(self, people: list, transaction: str | None = None) -> None:
        current_org_id()      # resolved before the try: a missing org raises, it is not a failed read
        try:
            if people:
                await self.batch_upsert_nodes([p.to_arango_person() for p in people], CollectionNames.PEOPLE.value, transaction)
        except Exception:
            raise      # as the Neo4j and Arango providers: the caller must not add edges for people that were not written

    async def update_node_if_match(self, key: str, collection: str, node: dict, match_field: str, match_value: Any,  # noqa: ANN401
                                   transaction: str | None = None, *, expected: dict | None = None) -> bool:
        """Replace the document (as ``SET n = $node``) only while ``match_field`` still equals ``match_value`` and every field of ``expected``
        holds (``None`` means absent), so no overwrite slips between the check and the write. A record keeps its stored
        ``RECORD_FIELDS_A_REPLACE_KEEPS``: the trigger counts attrRev on from OLD, and the claims are the claim writers' alone."""
        refuse_claims_in_replacement(collection, node)
        org = current_org_id()
        if match_value is None:      # a node without the field is not 'null': as Neo4j's ``n[f] = null``, never a match
            return False
        doc = _node(node, collection)
        doc["id"] = key
        self._validator.validate_node(collection, doc)
        kept = list(RECORD_FIELDS_A_REPLACE_KEEPS) if collection == CollectionNames.RECORDS.value else []

        async def go(tx: Tx) -> int:
            # The row lock first, in a statement of its own (as update_node_fields_if_match): the expectation is an anti-join, which a writer that
            # waited for the lock does not re-check against the row it then updates.
            await tx.execute("/* pipeshub:graph.lock_node */ SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = $3 FOR UPDATE", org, collection, key)
            # Only top-level nulls are dropped (as Neo4j's ``SET n = $node`` and update_node do); jsonb_strip_nulls would also drop a null inside a nested value.
            return await tx.fetchval("""/* pipeshub:graph.update_node_if_match */ WITH u AS (UPDATE graph.nodes n
            SET doc = (SELECT coalesce(jsonb_object_agg(_nv.key, _nv.value), '{}'::jsonb) FROM jsonb_each($5::jsonb) AS _nv WHERE _nv.value <> 'null'::jsonb)
                || (SELECT coalesce(jsonb_object_agg(k.key, k.value), '{}'::jsonb) FROM jsonb_each(n.doc) k WHERE k.key = ANY($8::text[]))
            WHERE n.org_id = $1 AND n.coll = $2 AND n.id = $3 AND n.doc->$4::text = $6::jsonb
                AND NOT EXISTS (SELECT 1 FROM jsonb_each($7::jsonb) f WHERE n.doc->f.key IS DISTINCT FROM f.value AND NOT (f.value = 'null'::jsonb AND n.doc->f.key IS NULL))
                RETURNING 1) SELECT count(*) FROM u""", org, collection, key, match_field, _j(doc), _j(match_value), _j(_expected(expected or {})), kept)
        return bool(await self._q(go, transaction, write=True))

    async def remove_nodes_by_field(self, collection: str, field_name: str, *, field_value: str | int | bool | None, transaction: str | None = None) -> int:
        refuse_key_field(field_name)
        org = current_org_id()
        if field_value is None:      # as Neo4j's ``n.f = null``: never true, so nothing (a node lacking the field is not removed)
            return 0

        async def go(tx: Tx) -> int:
            ids = [r["id"] for r in await tx.fetch("""/* pipeshub:graph.remove_nodes_by_field */ SELECT id FROM graph.nodes
                WHERE org_id = $1 AND coll = $2 AND doc->$3::text = $4::jsonb""", org, collection, field_name, _j(field_value))]
            if ids and collection == CollectionNames.RECORDS.value:      # a record goes with its type documents and blocks
                await _remove_records(tx, org, ids)
            elif ids:
                await _sweep_edges(tx, org, _EDGE_COLLS, [f"{collection}/{i}" for i in ids])
                await tx.execute("/* pipeshub:graph.remove_nodes_by_field_delete */ DELETE FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = ANY($3::text[])", org, collection, ids)
            return len(ids)
        return await self._q(go, transaction, write=True)

    async def get_file_record_by_id(
        self,
        record_id: str,
        transaction: str | None = None
    ) -> FileRecord | None:
        """Get a file record by its internal ID.

        None means the file or its record is not stored. A read that fails
        raises GraphQueryError: callers act on None by treating the file as gone.
        """
        current_org_id()      # resolved before the try: a missing org raises, it is not a failed read
        try:
            file = await self.get_document(
                record_id, CollectionNames.FILES.value, transaction, raise_on_error=True
            )
            if not file:
                return None

            record = await self.get_document(
                record_id, CollectionNames.RECORDS.value, transaction, raise_on_error=True
            )
            if not record:
                return None

            return FileRecord.from_arango_record(file, record)

        except Exception as e:
            raise GraphQueryError(f"Could not read file record {record_id}") from e

    async def get_record_owner_source_user_email(self, record_id: str, transaction: str | None = None, *, raise_on_error: bool = False) -> str | None:
        """The email of a user or source account holding an OWNER grant of type USER on the record or on what it inherits permissions from (8 hops), the nearest first."""
        org = current_org_id()
        try:
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_record_owner_source_user_email */ WITH RECURSIVE anc(coll, id, depth) AS (
                  SELECT n.coll, n.id, 0 FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = $2
                  UNION
                  SELECT i.to_coll, i.to_id, a.depth + 1 FROM anc a JOIN graph.edges i ON i.org_id = $1 AND i.coll = 'inheritPermissions'
                    AND i.from_coll = a.coll AND i.from_id = a.id WHERE a.depth < 8)
                SELECT u.doc->>'email' AS email FROM anc JOIN graph.edges p ON p.org_id = $1 AND p.coll = 'permission' AND p.from_coll IN ('users', 'sourceAccounts') AND p.to_coll = anc.coll
                  AND p.to_id = anc.id AND p.doc->>'role' = 'OWNER' AND p.doc->>'type' = 'USER'
                  JOIN graph.nodes u ON u.org_id = $1 AND u.coll = p.from_coll AND u.id = p.from_id AND u.doc->>'email' IS NOT NULL ORDER BY anc.depth, u.id LIMIT 1""", org, record_id), transaction)
            return rows[0]["email"] if rows else None
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_record_owner_source_user_email")
            return None

    async def get_message_id_header_by_key(self, record_key: str, collection: str, transaction: str | None = None) -> str | None:
        org = current_org_id()
        try:
            return await self._q(lambda tx: tx.fetchval("/* pipeshub:graph.get_message_id_header_by_key */ SELECT doc->>'messageIdHeader' FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = $3",
                                                        org, collection, record_key), transaction)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_message_id_header_by_key", record_id=record_key)
            return None


    # ---- linked records, failed records, documents by status, departments, and what is left of a connector's sync ----
    async def filter_linked_record_ids(self, record_ids: list[str], transaction: str | None = None) -> list[str]:
        """The records among ``record_ids`` that belong to a record group or have a canonical hierarchy parent, in the order asked."""
        org = current_org_id()
        ids = list(dict.fromkeys(record_ids))
        if not ids:
            return []
        found = {r["id"] for r in await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.filter_linked_record_ids */ SELECT r.id FROM graph.nodes r
            WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = ANY($2::text[])
              AND (EXISTS (SELECT 1 FROM graph.edges b JOIN graph.nodes g ON g.org_id = b.org_id AND g.coll = 'recordGroups' AND g.id = b.to_id
                           WHERE b.org_id = r.org_id AND b.coll = 'belongsTo' AND b.from_coll = 'records' AND b.from_id = r.id AND b.to_coll = 'recordGroups')
                   OR EXISTS (SELECT 1 FROM graph.edges p WHERE p.org_id = r.org_id AND p.coll = 'nodeRelations' AND p.to_coll = 'records' AND p.to_id = r.id
                              AND p.doc->>'relationshipType' = ANY($3::text[])))""", org, ids, list(CANONICAL_PARENT_RELATION_TYPES)), transaction)}
        return [i for i in ids if i in found]

    async def _key_by_external(self, external_id: str, connector_id: str | None, transaction: str | None) -> str | None:
        org = current_org_id()
        try:
            return await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.key_by_external_id */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'records'
                AND doc->>'externalRecordId' = $2 AND ($3::text IS NULL OR doc->>'connectorId' = $3) ORDER BY id LIMIT 1""", org, external_id, connector_id), transaction)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="_key_by_external")
            return None

    async def _ref_link_rows(self, doc_ids: list[str], org_id: str | None = None) -> list[dict[str, Any]]:
        # The org's links only: a storage document belongs to one org (the storage service reads it by org and id, and the push asks it in the
        # caller's org first), and a record of another org naming its id is not a link the platform wrote to it.
        current_org_id()      # no org or a system context is an error, not the jobs role's refusal
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.ref_links */ SELECT doc_id, kind, node_id, origin, connector_name, connector_id
            FROM graph.ref_links($1::text[], $2, $3, $4)""", doc_ids, OriginTypes.UPLOAD.value, Connectors.KNOWLEDGE_BASE.value, REF_LINKS_PER_DOC), None)
        return [{"docId": r["doc_id"], "recordId": r["node_id"], "kind": r["kind"], "origin": r["origin"],
                 "connectorName": r["connector_name"], "connectorId": r["connector_id"]} for r in rows]

    async def get_records_by_external_ids(self, org_id: str, external_record_ids: list[str], connector_names: list[str]) -> list[dict[str, str]]:
        ids, names = _uniq(external_record_ids), set(connector_names)
        if not ids or not names:
            return []
        org = current_org_id()
        # The function that takes long ids refuses the whole list for one of more than 2000 characters, which no item of a source has.
        short, long = [x for x in ids if 0 < len(x) <= 200], [x for x in ids if 200 < len(x) <= 2000]

        async def go(tx: Tx) -> list[Any]:
            found: list[Any] = []
            async with seeks(tx):
                for i in range(0, len(short), 1000):
                    found += await tx.fetch(COPIES_OF_ITEMS, org, org_id, short[i:i + 1000], OriginTypes.UPLOAD.value, Connectors.KNOWLEDGE_BASE.value, _COPIES_READ)
                rows = [r for r in found if r["live"] and r["connector_name"] in names]
                read, held = Counter(r["external_id"] for r in found), Counter(r["external_id"] for r in rows)
                # Cut before enough of them were found that count: the rest of these items' copies are read as those of a long id.
                cut = {x for x, n in read.items() if n >= _COPIES_READ and held[x] < MAX_INDEXED_COPIES_PER_ITEM}
                rows, by_connector = [r for r in rows if r["external_id"] not in cut], [*long, *sorted(cut)]
                for i in range(0, len(by_connector), 1000):
                    rows += await tx.fetch(COPIES_OF_LONG_IDS, org, org_id, by_connector[i:i + 1000])
            return rows
        try:
            rows = await self._q(go, None)
        except Exception as e:
            raise GraphQueryError("Could not look up records by external id") from e
        # The bound is the call's, as on the other stores; it takes the first copy of every item before the second of any, so an item with very many leaves none out.
        copies: dict[str, list[dict[str, str]]] = {}
        for r in sorted((r for r in rows if r["connector_name"] in names), key=lambda r: r["id"]):
            copies.setdefault(r["external_id"], []).append({"id": r["id"], "externalRecordId": r["external_id"], "connectorName": r["connector_name"]})
        turns = [c for turn in zip_longest(*copies.values()) for c in turn if c is not None]
        return turns[:len(ids) * MAX_INDEXED_COPIES_PER_ITEM]

    async def get_record_key_by_external_id(self, external_id: str, connector_id: str, transaction: str | None = None) -> str | None:
        return await self._key_by_external(external_id, connector_id, transaction)

    async def get_failed_records_by_org(self, org_id: str, connector_id: str, transaction: str | None = None) -> list[dict]:
        """The live records of the connector whose indexing failed; another org's id reads as none."""
        org = current_org_id()
        try:
            if org_id != org:
                return []
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_failed_records_by_org */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'records'
                AND doc->>'connectorId' = $2 AND doc->>'indexingStatus' = 'FAILED' AND doc->>'orgId' = $1 AND doc->>'isDeleted' IS DISTINCT FROM 'true' ORDER BY id""", org, connector_id), transaction)
            return [_arango(_doc(r["doc"]), "records") for r in rows]
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_failed_records_by_org")
            return []

    async def get_documents_by_status(self, collection: str, status: str, transaction: str | None = None) -> list[dict]:
        """Every document of the collection in this org with this indexing status. A read by a document field of a whole collection: there is no index for it."""
        org = current_org_id()
        try:
            rows = await self._q(lambda tx: tx.fetch("/* pipeshub:graph.get_documents_by_status */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND doc->>'indexingStatus' = $3 ORDER BY id",
                                                     org, collection, status), transaction)
            return [_arango(_doc(r["doc"]), collection) for r in rows]
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_documents_by_status")
            return []

    async def get_departments(self, org_id: str | None = None, transaction: str | None = None) -> list[str]:
        """The names of the departments with no org or the given one. Another org's id reads as none; a department without a name is left out."""
        org = current_org_id()
        try:
            if org_id and org_id != org:
                return []
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_departments */ SELECT doc->>'departmentName' AS name FROM graph.nodes WHERE org_id = $1 AND coll = 'departments'
                AND doc->>'departmentName' IS NOT NULL AND ($2::text IS NULL OR doc->>'orgId' IS NULL OR doc->>'orgId' = $2) ORDER BY id""", org, org_id or None), transaction)
            return [r["name"] for r in rows]
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="get_departments")
            return []

    async def delete_sync_points_by_connector_id(self, connector_id: str, transaction: str | None = None) -> tuple[int, bool]:
        """Deletes the connector's sync points, except those stored with ``keepOnFullSync: true`` (see the interface):
        (how many, whether all went)."""
        org = current_org_id()

        async def go(tx: Tx) -> int:
            ids = [r["id"] for r in await tx.fetch("""/* pipeshub:graph.delete_sync_points_by_connector_id */ SELECT id FROM graph.nodes
                WHERE org_id = $1 AND coll = 'syncPoints' AND doc->>'connectorId' = $2
                AND NOT (doc @> '{"keepOnFullSync": true}')""", org, connector_id)]
            if ids:
                await _sweep_edges(tx, org, _EDGE_COLLS, [f"syncPoints/{i}" for i in ids])
                await tx.execute("/* pipeshub:graph.delete_sync_points_by_connector_id_delete */ DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'syncPoints' AND id = ANY($2::text[])", org, ids)
            return len(ids)
        try:
            return (await self._q(go, transaction, write=True), True)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="delete_sync_points_by_connector_id", connector_id=connector_id)
            return (0, False)

    async def delete_connector_sync_edges(self, connector_id: str, transaction: str | None = None) -> tuple[int, bool]:
        """Deletes the edges a sync made around the connector's records, groups, roles and groups of users and its app, all or none; the nodes and type links stay."""
        current_org_id()
        try:
            node_ids = (await self.collect_connector_entities(connector_id, transaction)).get("all_node_ids") or []
            if not node_ids:
                return (0, True)
            n, failed = await self._delete_all_edges_for_nodes(transaction or "", node_ids, [
                "belongsTo", "nodeRelations", "permission", "inheritPermissions", "userAppRelation", "entityRelations", "anyone"])
            return (n, not failed)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="delete_connector_sync_edges", connector_id=connector_id)
            return (0, False)

    async def reap_stale_external_app_relations(self, connector_id: str, transaction: str | None = None) -> int:
        """Drops the external-collaborator membership edges of the app whose grant is gone (a USER grant on a live record or group of the connector, directly or
        through a group, role or team that exists), then the persons left with no edge at all; returns how many persons went. A member who is not flagged external is never touched."""
        org = current_org_id()

        async def go(tx: Tx) -> int:
            # The org's lock shared, then the app's exclusively (common.grant_locks): every writer of a grant of the app holds the app's shared, and a
            # writer of a team's membership the org's exclusively, until its transaction ends, so this unit waits for each and the next statements read
            # its grants, or the writer waits for this unit, whose decision then predates them.
            # Then the flagged edges, which a writer of a membership updates in place.
            if self._REAPER_HOLDS_APP_LOCK:      # off only in the test that shows what the lock prevents
                await tx.execute("/* pipeshub:graph.reap_lock_org */ SELECT pg_advisory_xact_lock_shared(hashtextextended('grant_org:' || $1, 0))", org)
                await tx.execute("/* pipeshub:graph.reap_lock_app */ SELECT pg_advisory_xact_lock(hashtextextended('grant_app:' || $1 || ':' || $2, 0))", org, connector_id)
            await tx.execute("""/* pipeshub:graph.reap_lock_external_edges */ SELECT 1 FROM graph.edges u WHERE u.org_id = $1 AND u.coll = 'userAppRelation'
                AND u.to_coll = 'apps' AND u.to_id = $2 AND u.doc->>'isExternalUser' = 'true' FOR UPDATE""", org, connector_id)
            # Two passes (common.grant_locks): a flagged edge no grant keeps is marked with this transaction's id; a later pass removes it once
            # every transaction open at the mark has ended and it is still marked (a membership write clears the mark) and still kept by nothing.
            gone = await tx.fetch("""/* pipeshub:graph.reap_stale_external_edges */ WITH j AS (
                  SELECT u.from_coll, u.from_id, u.doc->>'reapMarkXid' AS mark,
                    (NOT EXISTS (SELECT 1 FROM graph.edges g JOIN graph.nodes t ON t.org_id = g.org_id AND t.coll = g.to_coll AND t.id = g.to_id
                                      WHERE g.org_id = $1 AND g.coll = 'permission' AND g.from_coll = u.from_coll AND g.from_id = u.from_id AND g.doc->>'type' = 'USER'
                                        AND g.to_coll IN ('records', 'recordGroups') AND t.doc->>'connectorId' = $2 AND t.doc->>'isDeleted' IS DISTINCT FROM 'true')
                      AND NOT EXISTS (SELECT 1 FROM graph.edges m JOIN graph.edges g ON g.org_id = m.org_id AND g.coll = 'permission' AND g.from_coll = m.to_coll AND g.from_id = m.to_id
                                        AND g.to_coll IN ('records', 'recordGroups')
                                      JOIN graph.nodes t ON t.org_id = g.org_id AND t.coll = g.to_coll AND t.id = g.to_id
                                      JOIN graph.nodes mg ON mg.org_id = m.org_id AND mg.coll = m.to_coll AND mg.id = m.to_id
                                      WHERE m.org_id = $1 AND m.coll = 'permission' AND m.from_coll = u.from_coll AND m.from_id = u.from_id AND m.doc->>'type' = 'USER'
                                        AND m.to_coll IN ('groups', 'roles', 'teams') AND t.doc->>'connectorId' = $2 AND t.doc->>'isDeleted' IS DISTINCT FROM 'true')) AS stale
                  FROM graph.edges u WHERE u.org_id = $1 AND u.coll = 'userAppRelation' AND u.to_coll = 'apps' AND u.to_id = $2
                    AND u.doc->>'isExternalUser' = 'true'),
                marked AS (UPDATE graph.edges m SET doc = m.doc || jsonb_build_object('reapMarkXid', txid_current()::text, 'reapMarkedAt', $3::bigint)
                  FROM j WHERE m.org_id = $1 AND m.coll = 'userAppRelation' AND m.to_coll = 'apps' AND m.to_id = $2 AND m.from_coll = j.from_coll
                    AND m.from_id = j.from_id AND j.stale AND j.mark IS NULL RETURNING 1),
                cleared AS (UPDATE graph.edges c SET doc = c.doc - 'reapMarkXid' - 'reapMarkedAt'
                  FROM j WHERE c.org_id = $1 AND c.coll = 'userAppRelation' AND c.to_coll = 'apps' AND c.to_id = $2 AND c.from_coll = j.from_coll
                    AND c.from_id = j.from_id AND NOT j.stale AND j.mark IS NOT NULL RETURNING 1)
                DELETE FROM graph.edges d USING j
                WHERE d.org_id = $1 AND d.coll = 'userAppRelation' AND d.to_coll = 'apps' AND d.to_id = $2 AND d.from_coll = j.from_coll AND d.from_id = j.from_id
                  AND j.stale AND j.mark IS NOT NULL AND pg_snapshot_xmin(pg_current_snapshot()) > j.mark::xid8
                  AND d.doc->>'isExternalUser' = 'true' AND d.doc->>'reapMarkXid' = j.mark      -- on the row too: a mark cleared since is checked on it
                RETURNING d.from_coll, d.from_id, j.mark""", org, connector_id, get_epoch_timestamp_in_ms())
            log_reaped(self.logger, connector_id, [{"principal_collection": r["from_coll"], "principal_id": r["from_id"], "mark": r["mark"]} for r in gone])
            people = sorted({r["from_id"] for r in gone if r["from_coll"] == "person"})
            if not people:
                return 0
            # Each person's email lock first (upsert_person_by_email's, which a writer of a grant from the person holds to its commit), then the
            # edges in a statement of its own: a grant committed by then keeps the person, and a writer that comes later finds it gone and creates it.
            await tx.execute("""/* pipeshub:graph.reap_lock_persons */ SELECT pg_advisory_xact_lock(hashtextextended('person:' || $1 || ':' || e.email, 0))
                FROM (SELECT DISTINCT p.doc->>'email' AS email FROM graph.nodes p WHERE p.org_id = $1 AND p.coll = 'person' AND p.id = ANY($2::text[])
                  AND p.doc->>'email' IS NOT NULL ORDER BY 1) e""", org, people)
            return await tx.fetchval("""/* pipeshub:graph.reap_stranded_persons */ WITH d AS (DELETE FROM graph.nodes p WHERE p.org_id = $1 AND p.coll = 'person' AND p.id = ANY($2::text[])
                AND NOT EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = p.org_id AND ((e.from_coll = 'person' AND e.from_id = p.id) OR (e.to_coll = 'person' AND e.to_id = p.id)))
                RETURNING 1) SELECT count(*) FROM d""", org, people)
        try:
            return await self._q(go, transaction, write=True)
        except Exception as e:
            if self.is_write_conflict(e):
                raise      # the caller's transaction is aborted: raised, so it runs again
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="reap_stale_external_app_relations", connector_id=connector_id)
            return 0

    async def find_next_queued_duplicate(self, record_id: str, transaction: str | None = None, *, raise_on_error: bool = False) -> dict | None:
        """A queued, live record with the same md5 (and the same size when the reference has one) in the reference record's own org; none when the
        reference has no md5 or no org (the comparison is then null and matches nothing). The candidates come from the md5 index (graph_0043)."""
        org = current_org_id()
        try:
            md5 = await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.find_next_queued_duplicate_ref */ SELECT doc->>'md5Checksum' FROM graph.nodes
                WHERE org_id = $1 AND coll = 'records' AND id = $2""", org, record_id), transaction)
            if md5 is None:
                return None
            ids = await self._md5_candidates(md5, transaction)
            if ids is not None and not ids:
                return None
            d = await self._one("""/* pipeshub:graph.find_next_queued_duplicate */ SELECT n.doc FROM graph.nodes r JOIN graph.nodes n ON n.org_id = r.org_id AND n.coll = 'records'
                AND n.doc->>'md5Checksum' = $3 AND n.doc->>'orgId' = r.doc->>'orgId' AND n.id <> r.id AND n.doc->>'indexingStatus' = 'QUEUED'
                AND coalesce((n.doc->>'isDeleted')::boolean, false) = false AND n.doc->>'refreshIntentId' IS NULL AND (r.doc->>'sizeInBytes' IS NULL OR n.doc->>'sizeInBytes' = r.doc->>'sizeInBytes')
                __NARROW__
                WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = $2 ORDER BY n.id LIMIT 1""".replace("__NARROW__", "AND n.id = ANY($4::text[])" if ids is not None else ""), org, record_id, md5, *([ids] if ids is not None else []),
                                transaction=transaction)
            return _arango(d, "records") if d else None
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="find_next_queued_duplicate")
            return None

    async def get_connector_instances_with_filters(self, collection: str, scope: str | None = None, user_id: str | None = None, *, is_admin: bool = False,
                                                   search: str | None = None, page: int = 1, limit: int = 20, transaction: str | None = None) -> tuple[list[dict], int]:
        """One page of the instances the user may see, newest first, and the total. An admin sees the team's and their own; anyone else only their own (with no user: an admin sees the team's, anyone else nothing). ``search`` is a literal, case-insensitive "contains" on name, type and group (the Neo4j provider reads it as a regular expression)."""
        org = current_org_id()
        pattern = None if not search else "%" + search.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        try:
            rows = await self._lrows("""/* pipeshub:graph.get_connector_instances_with_filters */ SELECT n.doc, count(*) OVER () AS total FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = $2 AND ($3::text IS NULL OR n.doc->>'scope' = $3)
                  AND CASE WHEN $4 THEN (n.doc->>'scope' = 'team' OR n.doc->>'createdBy' = $5::text) ELSE n.doc->>'createdBy' = $5::text END
                  AND ($6::text IS NULL OR lower(n.doc->>'name') LIKE $6 OR lower(n.doc->>'type') LIKE $6 OR lower(n.doc->>'appGroup') LIKE $6)
                ORDER BY CASE WHEN jsonb_typeof(n.doc->'createdAtTimestamp') = 'number' THEN (n.doc->>'createdAtTimestamp')::numeric END DESC NULLS LAST, n.id OFFSET $7 LIMIT $8""",
                                  org, collection, scope or None, is_admin, user_id, pattern, (max(page, 1) - 1) * limit, limit, transaction=transaction)
            if rows:
                return [_arango(_doc(r["doc"]), collection) for r in rows], rows[0]["total"]
            total = await self._lrows("""/* pipeshub:graph.get_connector_instances_with_filters_total */ SELECT count(*) AS n FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = $2 AND ($3::text IS NULL OR n.doc->>'scope' = $3)
                  AND CASE WHEN $4 THEN (n.doc->>'scope' = 'team' OR n.doc->>'createdBy' = $5::text) ELSE n.doc->>'createdBy' = $5::text END
                  AND ($6::text IS NULL OR lower(n.doc->>'name') LIKE $6 OR lower(n.doc->>'type') LIKE $6 OR lower(n.doc->>'appGroup') LIKE $6)""",
                                      org, collection, scope or None, is_admin, user_id, pattern, transaction=transaction)
            return [], total[0]["n"]
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_connector_instances_with_filters")
            return [], 0

    async def get_connector_stats(self, org_id: str, connector_id: str, transaction: str | None = None, *, include_entities: bool = True) -> dict:
        """Record counts of a collection (records that belong to its app) or a connector (records of the record groups that chain up to its app, up to 10 hops),
        by type, indexing, extraction and entities state; a record in several groups counts once; internal, placeholder, deleted and folder records stay out.
        ``include_entities`` changes nothing here: the kept counts already hold the entities state, and the walk that stands in for them still counts it."""
        org = current_org_id()
        statuses = [s.value for s in ProgressStatus]
        try:
            app = await self._one("/* pipeshub:graph.get_connector_stats_app */ SELECT doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = $2",
                                  org, connector_id, transaction=transaction)
            is_kb = bool(app) and app.get("type") == Connectors.KNOWLEDGE_BASE.value
            rows, reasons = [], None
            if org_id == org:
                async def kept_counts(tx: Any) -> tuple[list[dict] | None, list | None]:  # noqa: ANN401
                    kept = await connector_stats.read(tx, org, connector_id)
                    if kept is None:
                        return None, None
                    return kept, await tx.fetch(STATS_REASONS, connector_id, list(STATS_REASONED_STATUSES), FOLDER_MIME_TYPES)
                # the kept counts and their reasons, in one snapshot (a caller's transaction reads statement by statement, so it walks); None: the walk answers
                # and so does an id the reasons' vetted read refuses
                kept, reasons = (None, None) if transaction or not 0 < len(connector_id) <= 200 else await self._q(kept_counts, None, isolation="repeatable_read")
                rows = kept if kept is not None else await self._lrows(STATS_KB if is_kb else STATS_CONNECTOR, org, connector_id, FOLDER_MIME_TYPES,
                                                                       list(STATS_REASONED_STATUSES), transaction=transaction)
            result = build_connector_stats_response([dict(r) for r in rows], statuses, org_id, connector_id, origin="COLLECTION" if is_kb else "CONNECTOR",
                                                    reasons=None if reasons is None else [dict(r) for r in reasons])
            return {"success": True, "data": result}
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="get_connector_stats")
            return {"success": False, "message": str(e), "data": None}

    # ---- the vector membership backfill: the next app to walk, and its records a page at a time ------------------------------------------------
    async def get_app_needing_vector_membership_backfill(self, transaction: str | None = None) -> dict | None:
        """The first connector instance (lowest id, byte order) not marked backfilled and not being deleted: under an org context that org's, under a system
        context (the indexing loop) any org's, through the vetted cross-org read of instances. Neo4j picks an arbitrary one; the order makes the walk repeatable."""
        if current_or_system().kind == "system":
            # every instance is read, a page at a time to the end: a capped read would answer None while apps past the cap still need the walk.
            # graph.system_apps orders by the database collation; the walk's order is byte order, as under an org context (ORDER BY n.id COLLATE "C").
            # a strict < keeps the first of equal ids, so apps sharing an id across orgs keep the read's (id, org) order.
            best, best_id = None, b""
            async for page in self._system_app_pages():
                for a in page:
                    key = str(a["_key"]).encode()
                    if a.get("vectorMembershipBackfilled") in (None, False) and (a.get("status") or "") != "DELETING" and (best is None or key < best_id):
                        best, best_id = a, key
            return best
        d = await self._one("""/* pipeshub:graph.get_app_needing_vector_membership_backfill */ SELECT doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'apps'
            AND coalesce(n.doc->'vectorMembershipBackfilled', 'null'::jsonb) IN ('null'::jsonb, 'false'::jsonb) AND coalesce(n.doc->>'status', '') <> 'DELETING'
            ORDER BY n.id COLLATE "C" LIMIT 1""", current_org_id(), transaction=transaction)
        return _arango(d, "apps") if d else None

    async def page_records_for_vector_membership_backfill(self, connector_id: str, after_key: str | None, limit: int, transaction: str | None = None) -> list[dict]:
        """The connector's records after ``after_key`` in key order (byte order, as the cursor compares), as ``PAGE_RECORD_FIELDS``. A failure raises: an empty page
        reads as "finished" to the backfill, which would then mark the connector done having processed nothing. The ambient org's records only: the job binds the connector's own org."""
        n = max(1, int(limit))
        org = current_org_id()      # one org: a system scope raises, no org is guessed
        if isinstance(connector_id, str) and 0 < len(connector_id) <= 200 and len(after_key or "") <= 200 and n <= 1000:      # the vetted read of graph_0006
            rows = await self._lrows("/* pipeshub:graph.records_page_by_connector */ SELECT node_id AS id, doc FROM graph.records_page_by_connector($1, $2, $3)",
                                     connector_id, after_key or "", n, transaction=transaction)
        else:
            rows = await self._lrows("""/* pipeshub:graph.page_records_for_vector_membership_backfill */ SELECT n.id, n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records'
                AND n.doc->>'connectorId' = $2 AND ($3::text IS NULL OR n.id COLLATE "C" > $3::text COLLATE "C") ORDER BY n.id COLLATE "C" LIMIT $4""",
                                     org, connector_id, after_key or None, n, transaction=transaction)
        return [{"_key": r["id"], **{f: _doc(r["doc"]).get(f) for f in PAGE_RECORD_FIELDS if f != "_key"}} for r in rows]

    async def page_records_for_version_time(self, connector_id: str, after_key: str | None, limit: int, transaction: str | None = None) -> list[dict]:
        """The connector's records after ``after_key`` in key order, through the vetted ``graph.records_page_by_connector`` (graph_0006). Raises on a failure."""
        current_org_id()      # one org, as its two siblings below: a system scope raises
        n = max(1, min(int(limit), 1000))
        rows = await self._lrows("/* pipeshub:graph.records_page_by_connector */ SELECT node_id AS id, doc FROM graph.records_page_by_connector($1, $2, $3)",
                                 connector_id, after_key or "", n, transaction=transaction)
        return [{"_key": r["id"], **{f: _doc(r["doc"]).get(f) for f in VERSION_TIME_PAGE_FIELDS if f != "_key"}} for r in rows]

    async def get_version_time_pending_page(self, connector_id: str, limit: int, before: tuple[int, str] | None = None,
                                            transaction: str | None = None) -> list[dict]:
        """Through the vetted ``graph.records_version_time_pending`` (graph_0045): under row-level security a plain statement cannot seek its partial index."""
        current_org_id()
        n = max(1, min(int(limit), PENDING_PAGE_MAX))
        at, key = before if before is not None else (None, "")
        rows = await self._lrows("/* pipeshub:graph.records_version_time_pending */ SELECT node_id AS id, doc FROM graph.records_version_time_pending($1, $2, $3, $4)",
                                 connector_id, n, at, key, transaction=transaction)
        return [_arango({**_doc(r["doc"]), "id": r["id"]}, "records") for r in rows]

    async def count_version_time_pending(self, connector_id: str, transaction: str | None = None) -> int:
        current_org_id()
        return int(await self._q(lambda tx: tx.fetchval(
            "/* pipeshub:graph.records_version_time_pending_count */ SELECT graph.records_version_time_pending_count($1)", connector_id), transaction) or 0)

    async def _fetch_existing_file_names_in_parent(self, kb_id: str, parent_folder_id: str | None, transaction: str | None = None, *,
                                                   raise_on_error: bool = False) -> set[tuple[str, str, str]]:
        """``(lower name, mime type, lower extension)`` of the live files directly under the folder, or at the root of the knowledge base (its records that have no parent
        record and are not folders). A failure answers an empty set unless ``raise_on_error``."""
        org = current_org_id()
        try:
            if parent_folder_id is None:
                rows = await self._lrows("""/* pipeshub:graph.existing_file_names_in_kb_root */ SELECT r.doc->>'recordName' AS name, m.mime AS mime, m.ext AS ext
                    FROM graph.edges b JOIN graph.nodes kb ON kb.org_id = b.org_id AND kb.coll = 'apps' AND kb.id = b.to_id AND kb.doc->>'type' = 'KB'
                    JOIN graph.nodes r ON r.org_id = b.org_id AND r.coll = 'records' AND r.id = b.from_id
                    LEFT JOIN LATERAL (SELECT f.doc FROM graph.edges t JOIN graph.nodes f ON f.org_id = t.org_id
                        AND f.coll = 'files' AND f.id = t.to_id AND f.doc->>'isFile' = 'true' WHERE t.org_id = b.org_id AND t.coll = 'isOfType' AND t.from_coll = 'records'
                        AND t.from_id = r.id AND t.to_coll = 'files' ORDER BY f.id LIMIT 1) fd ON true
                    CROSS JOIN LATERAL (SELECT coalesce(r.doc->>'mimeType', fd.doc->>'mimeType') AS mime,
                        coalesce(fd.doc->>'extension', r.doc->>'extension') AS ext) m
                    WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'records' AND b.to_coll = 'apps' AND b.to_id = $2
                      AND coalesce((r.doc->>'isDeleted')::boolean, false) = false AND NOT m.mime = ANY($3::text[])
                      AND NOT EXISTS (SELECT 1 FROM graph.edges p WHERE p.org_id = b.org_id AND p.coll = 'nodeRelations' AND p.doc->>'relationshipType' = 'PARENT_CHILD'
                        AND p.from_coll = 'records' AND p.to_coll = 'records' AND p.to_id = r.id)""", org, kb_id, FOLDER_MIME_TYPES, transaction=transaction)
            else:
                rows = await self._lrows("""/* pipeshub:graph.existing_file_names_in_folder */ SELECT r.doc->>'recordName' AS name,
                        coalesce(r.doc->>'mimeType', f.doc->>'mimeType') AS mime, coalesce(f.doc->>'extension', r.doc->>'extension') AS ext
                    FROM graph.edges p JOIN graph.nodes r ON r.org_id = p.org_id AND r.coll = 'records' AND r.id = p.to_id
                    JOIN graph.edges t ON t.org_id = p.org_id AND t.coll = 'isOfType' AND t.from_coll = 'records' AND t.from_id = r.id AND t.to_coll = 'files'
                    JOIN graph.nodes f ON f.org_id = p.org_id AND f.coll = 'files' AND f.id = t.to_id AND f.doc->>'isFile' = 'true'
                    WHERE p.org_id = $1 AND p.coll = 'nodeRelations' AND p.doc->>'relationshipType' = 'PARENT_CHILD' AND p.from_coll = 'records' AND p.from_id = $2
                      AND p.to_coll = 'records' AND coalesce((r.doc->>'isDeleted')::boolean, false) = false""", org, parent_folder_id, transaction=transaction)
            return {(r["name"].lower(), str(r["mime"] or ""), file_extension_key(r["ext"])) for r in rows if r["name"]}
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="_fetch_existing_file_names_in_parent")
            return set()
