"""The record-filter engine's reads (``app.modules.retrieval.record_filter``) on PostgreSQL: a people clause's candidate
pages over the partial entity-relation indexes graph_0041 builds, the clause's predicate on given records, and the
copies of virtual record ids. Every statement is scoped to the bound org (row-level security, and ``org_id`` in each
predicate)."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.services.graph_db.common.record_filter_indexes import (
    POSTGRES_RECORD_FILTER_INDEXES,
)
from app.services.graph_db.common.record_visibility import sql_live_record
from app.services.graph_db.common.utils import people_param
from app.services.graph_db.dated_scope import READ_BUDGET_FACTOR
from app.services.graph_db.interface.graph_db_provider import record_filter_scope
from app.services.graph_db.postgres.access import ReachOverflow, app_of_org
from app.services.graph_db.postgres.base import PgBase, _j
from app.services.graph_db.postgres.entity_access import _PEOPLE_FILTER, _bound
from app.services.graph_db.postgres.permissions import (
    _DATE_FILTER,
    _META_FILTERS,
    _SEARCHABLE_GATE,
    _date_params,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.core.db import Tx
    from app.services.graph_db.common.record_filter_spec import PeopleSpec

# A record the search may read: the bound org's, live, indexed (or holding an indexed copy), with a virtual record id.
_RECORD = """r.org_id = $1 AND r.coll = 'records' AND r.doc->>'orgId' = $1 AND <gate>
              AND r.doc->'isDeleted' IS DISTINCT FROM 'true'::jsonb""".replace("<gate>", _SEARCHABLE_GATE)

_READY_SQL = """/* pipeshub:graph.record_filter_indexes_ready */ SELECT count(*) FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'graph' AND c.relname = ANY($1::text[]) AND i.indisvalid AND i.indisready"""

# $1 org, $2 node collection, $3 node id, $4 edge type, $5 ceiling. The person must be the org's.
_ESTIMATE_OUT_SQL = """/* pipeshub:graph.record_filter_estimate_out */ SELECT count(*) FROM (SELECT 1 FROM graph.edges e
    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.from_coll = 'records' AND e.to_id = $3 AND e.ekey = $4 AND e.to_coll = $2
      AND EXISTS (SELECT 1 FROM graph.nodes p WHERE p.org_id = $1 AND p.coll = $2 AND p.id = $3 AND p.doc->>'orgId' = $1)
    LIMIT $5) x"""
_ESTIMATE_IN_SQL = """/* pipeshub:graph.record_filter_estimate_in */ SELECT count(*) FROM (SELECT 1 FROM graph.edges e
    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.to_coll = 'records' AND e.from_id = $3 AND e.ekey = $4 AND e.from_coll = $2
      AND EXISTS (SELECT 1 FROM graph.nodes p WHERE p.org_id = $1 AND p.coll = $2 AND p.id = $3 AND p.doc->>'orgId' = $1)
    LIMIT $5) x"""

# One window of a stream (node, direction, edge type) in record order, read from the partial index; the record conditions
# are applied after the window, so the cursor is the last edge the window scanned. $1 org, $2 node collection, $3 node id,
# $4 edge type, $5 after, $6 window, $7 connectors.
_PAGE_OUT_SQL = """/* pipeshub:graph.record_filter_page_out */ WITH w AS (SELECT e.from_id AS rid FROM graph.edges e
    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.from_coll = 'records' AND e.to_id = $3 AND e.ekey = $4 AND e.to_coll = $2
      AND e.from_id > $5
      AND EXISTS (SELECT 1 FROM graph.nodes p WHERE p.org_id = $1 AND p.coll = $2 AND p.id = $3 AND p.doc->>'orgId' = $1)
    ORDER BY e.from_id LIMIT $6)
  SELECT (SELECT max(rid) FROM w) AS last, (SELECT count(*) FROM w) AS n, r.id, r.doc->>'virtualRecordId' AS vrid
  FROM (SELECT 1) one LEFT JOIN (w JOIN graph.nodes r ON <record> AND r.id = w.rid AND r.doc->>'connectorId' = ANY($7::text[])) ON true
  ORDER BY r.id""".replace("<record>", _RECORD)
_PAGE_IN_SQL = """/* pipeshub:graph.record_filter_page_in */ WITH w AS (SELECT e.to_id AS rid FROM graph.edges e
    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.to_coll = 'records' AND e.from_id = $3 AND e.ekey = $4 AND e.from_coll = $2
      AND e.to_id > $5
      AND EXISTS (SELECT 1 FROM graph.nodes p WHERE p.org_id = $1 AND p.coll = $2 AND p.id = $3 AND p.doc->>'orgId' = $1)
    ORDER BY e.to_id LIMIT $6)
  SELECT (SELECT max(rid) FROM w) AS last, (SELECT count(*) FROM w) AS n, r.id, r.doc->>'virtualRecordId' AS vrid
  FROM (SELECT 1) one LEFT JOIN (w JOIN graph.nodes r ON <record> AND r.id = w.rid AND r.doc->>'connectorId' = ANY($7::text[])) ON true
  ORDER BY r.id""".replace("<record>", _RECORD)

# $1 org, $2 record ids, $3 the clause (``people_param``).
_MATCHING_SQL = """/* pipeshub:graph.record_filter_matching */ SELECT r.id FROM graph.nodes r
    WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = ANY($2::text[]) AND r.doc->>'orgId' = $1
      <people>""".replace("<people>", _PEOPLE_FILTER)

# A record wins over a group or app sharing its id.
_NODE_KIND_ORDER = ("records", "recordGroups", "apps")
# $1 org, $2 node ids, $3 the collections in order. As on the graph stores: an app is the org's by the shared app rule
# (``app_of_org``: an app with no orgId only when the org links it); a record or group names its org, or names none and
# its connector is the org's app.
_ORG_NODE_KINDS_SQL = """/* pipeshub:graph.org_node_kinds */ SELECT DISTINCT ON (n.id) n.id, n.coll FROM graph.nodes n
    WHERE n.org_id = $1 AND n.coll = ANY($3::text[]) AND n.id = ANY($2::text[])
      AND CASE WHEN n.coll = 'apps' THEN <app_n> ELSE (n.doc->>'orgId' = $1 OR (coalesce(n.doc->>'orgId', '') = ''
        AND EXISTS (SELECT 1 FROM graph.nodes kh_nc WHERE kh_nc.org_id = n.org_id AND kh_nc.coll = 'apps'
          AND kh_nc.id = n.doc->>'connectorId' AND <app_c>))) END
      AND <live>
    ORDER BY n.id, array_position($3::text[], n.coll)""".replace("<live>", sql_live_record("n")).replace(
    "<app_n>", app_of_org("n", "$1")).replace("<app_c>", app_of_org("kh_nc", "$1"))

# $1 org, $2 vrids, $3 metadata filters, $4 limit, $5-$10 the date rule, $11/$12 the (vrid, id) cursor.
_COPIES_SQL = """/* pipeshub:graph.record_filter_vrid_copies */ SELECT r.id, r.doc->>'virtualRecordId' AS vrid,
      r.doc->>'connectorId' AS connector, r.doc->>'origin' AS origin FROM graph.nodes r
    WHERE <record> AND r.doc->>'virtualRecordId' = ANY($2::text[])
      AND r.doc->'isPlaceholder' IS DISTINCT FROM 'true'::jsonb AND r.doc->'isInternal' IS DISTINCT FROM 'true'::jsonb
      AND (r.doc->>'virtualRecordId' COLLATE "C", r.id COLLATE "C") > ($11::text COLLATE "C", $12::text COLLATE "C")
      AND NOT EXISTS (SELECT 1 FROM jsonb_to_recordset($3::jsonb) f(edge text, coll text, field text, vals jsonb) WHERE NOT EXISTS (
          SELECT 1 FROM graph.edges e JOIN graph.nodes m ON m.org_id = e.org_id AND m.coll = f.coll AND m.id = e.to_id
          WHERE e.org_id = $1 AND e.coll = f.edge AND e.from_coll = 'records' AND e.from_id = r.id AND m.doc->f.field IN (SELECT jsonb_array_elements(f.vals))))
      <dates>
    ORDER BY r.doc->>'virtualRecordId' COLLATE "C", r.id COLLATE "C" LIMIT $4""".replace("<record>", _RECORD).replace("<dates>", _DATE_FILTER)

_NODE_COLLECTIONS = (("users", "user_ids"), ("person", "person_ids"))


class RecordFilterMixin(PgBase):
    async def record_filter_indexes_ready(self) -> bool:
        """Both partial indexes valid and ready (built online by db.migrate, ``graph_0041``)."""
        if getattr(self, "_rf_ready", False):
            return True
        want = list(POSTGRES_RECORD_FILTER_INDEXES)
        n = await self._q(lambda tx: tx.fetchval(_READY_SQL, want), None)
        ready = int(n or 0) >= len(want)
        self._rf_ready = ready
        return ready

    @staticmethod
    def _rf_streams(spec: PeopleSpec) -> list[tuple[str, str, str, str]]:
        """(direction, node collection, node id, edge type), one per index range; out (record -> person) first."""
        nodes = [(coll, i) for coll, attr in _NODE_COLLECTIONS for i in getattr(spec, attr)]
        return [(d, coll, i, t) for d, types in (("out", spec.out_types), ("in", spec.in_types))
                for coll, i in nodes for t in types]

    async def record_filter_estimate(self, org_id: str, spec: PeopleSpec, *, connector_ids: Sequence[str], ceiling: int) -> int:
        """See ``IGraphDBProvider.record_filter_estimate``."""
        org = _bound(org_id)
        cap = max(1, int(ceiling))
        streams = self._rf_streams(spec)

        async def go(tx: Tx) -> int:
            total = 0
            for d, coll, node, edge_type in streams:
                total += int(await tx.fetchval(_ESTIMATE_OUT_SQL if d == "out" else _ESTIMATE_IN_SQL, org, coll, node, edge_type, cap) or 0)
                if total >= cap:
                    return cap
            return total
        return await self._q(go, None)

    async def record_filter_page(
        self, org_id: str, spec: PeopleSpec, *, connector_ids: Sequence[str], after: object, limit: int,
    ) -> tuple[list[tuple[str, str]], object]:
        """See ``IGraphDBProvider.record_filter_page``: one window of ``limit`` edges per stream, read in one transaction."""
        org = _bound(org_id)
        cursor: dict[str, str | None] = dict(after) if isinstance(after, dict) else {}
        window = max(1, int(limit))
        connectors = sorted(set(connector_ids))
        streams = [s for s in self._rf_streams(spec) if not ("|".join(s) in cursor and cursor["|".join(s)] is None)]

        async def go(tx: Tx) -> list[tuple[str, str]]:
            rows: list[tuple[str, str]] = []
            for d, coll, node, edge_type in streams:
                key = "|".join((d, coll, node, edge_type))
                found = await tx.fetch(_PAGE_OUT_SQL if d == "out" else _PAGE_IN_SQL,
                                       org, coll, node, edge_type, cursor.get(key) or "", window, connectors)
                rows.extend((str(f["id"]), str(f["vrid"])) for f in found if f["id"] is not None)
                head = found[0] if found else None
                n = int(head["n"] or 0) if head is not None else 0
                cursor[key] = str(head["last"]) if head is not None and n >= window and head["last"] else None
            return rows
        rows = await self._q(go, None)
        for d, coll, node, edge_type in self._rf_streams(spec):
            cursor.setdefault("|".join((d, coll, node, edge_type)), None)
        done = all(v is None for v in cursor.values())
        return rows, (None if done else cursor)

    async def record_filter_matching(self, org_id: str, spec: PeopleSpec, record_ids: Sequence[str]) -> set[str]:
        """See ``IGraphDBProvider.record_filter_matching``: the clause probed from each record (its own edges)."""
        org = _bound(org_id)
        ids = sorted({i for i in record_ids if i})
        if not ids:
            return set()
        clause = _j(people_param([spec.as_ref()]))
        rows = await self._q(lambda tx: tx.fetch(_MATCHING_SQL, org, ids, clause), None)
        return {str(r["id"]) for r in rows}

    async def org_node_kinds(self, org_id: str, node_ids: Sequence[str]) -> dict[str, str]:
        """See ``IGraphDBProvider.org_node_kinds``: the bound org's live records, record groups and apps by key."""
        org = _bound(org_id)
        # A NUL byte cannot be in a stored id (text refuses it), so such an id names nothing.
        ids = sorted({i for i in node_ids if i and "\x00" not in i})
        if not ids:
            return {}
        rows = await self._q(lambda tx: tx.fetch(_ORG_NODE_KINDS_SQL, org, ids, list(_NODE_KIND_ORDER)), None)
        return {str(r["id"]): str(r["coll"]) for r in rows}

    async def record_filter_readable(
        self,
        user_id: str,
        org_id: str,
        *,
        connector_ids: Sequence[str],
        filters: Mapping[str, Any] | None,
        time_range: Mapping[str, Any] | None,
        exclude_app_ids: frozenset[str] = frozenset(),
        ceiling: int,
    ) -> tuple[list[str], bool]:
        """See ``IGraphDBProvider.record_filter_readable``: ``get_accessible_virtual_record_copies``'s read (``_accessible_records``) with
        each of its reads before the access check cut a row past ``READ_BUDGET_FACTOR * ceiling`` and the answer a vrid past ``ceiling``.
        Raises with no org bound (``_accessible_records`` reads the bound org)."""
        _bound(org_id)
        if not connector_ids:
            return [], True
        if not await self.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id):
            return [], False
        try:
            found = await self._accessible_records(  # type: ignore[attr-defined]
                user_id, org_id, record_filter_scope(filters, connector_ids), dict(time_range) if time_range else None,
                raise_on_error=True, exclude_app_ids=exclude_app_ids, copies=True,
                cap=READ_BUDGET_FACTOR * max(1, int(ceiling)), result_cap=max(0, int(ceiling)),
            )
        except ReachOverflow:
            return [], False
        return sorted(found), True

    async def get_vrid_copies(
        self,
        org_id: str,
        vrids: Sequence[str],
        *,
        metadata_filters: Mapping[str, list[str]] | None,
        time_range: Mapping[str, Any] | None,
        after: tuple[str, str] | None,
        limit: int,
    ) -> list[tuple[str, str, str, str]]:
        """See ``IGraphDBProvider.get_vrid_copies``: read by the virtual record id index (``nodes_record_vrid``)."""
        org = _bound(org_id)
        wanted = sorted({v for v in vrids if v})
        if not wanted:
            return []
        filters = dict(metadata_filters or {})
        meta = _j([{"edge": e, "coll": c, "field": f, "vals": filters[k]} for k, e, c, f in _META_FILTERS if filters.get(k)])
        after_v, after_id = after or ("", "")
        rows = await self._q(lambda tx: tx.fetch(
            _COPIES_SQL, org, wanted, meta, max(1, int(limit)), *_date_params(dict(time_range) if time_range else None), after_v, after_id,
        ), None)
        return [(str(r["id"]), str(r["vrid"]), str(r["connector"] or ""), str(r["origin"] or "")) for r in rows]
