"""Knowledge-graph entity search on PostgreSQL: the records of an entity, the ones a user holds a role on, what a user can reach, and the entity index.

The answers are those of ``Neo4jProvider``. Every statement binds the ambient org and the org argument matches the documents' ``orgId``. A failed read
raises: nothing here answers "empty" or "all" for "failed". A list of ids or connectors that is empty matches nothing, and an empty ``within`` admits nothing.
``get_permitted_entity_records`` is not the access decision (it reads the access rule only so far that a record needing its own grant, RESTRICTED or PARENT_AND_GRANT, takes its role from its own grants alone, never from what it inherits, and it does not read the connector gate): its callers decide each row with ``check_access``.
Every statement is a literal with bound parameters.
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    AccessLimit,
    CollectionNames,
    Connectors,
)
from app.core.org_context import OrgMismatch, current_org_id
from app.models.entities import EntityType
from app.models.permission import RETIRED_ROLES
from app.models.source_dates import (
    DATED_ONLY_TIME_RANGE_KEY,
    SOURCE_TIMESTAMP_ORIGIN_FIELD,
    upload_times_undated,
)
from app.schema.arango.documents import record_schema
from app.services.graph_db.common.app_opens import is_app_level
from app.services.graph_db.common.app_visibility import sql_app_served
from app.services.graph_db.common.record_query_rows import CandidateKey
from app.services.graph_db.common.record_visibility import HAS_INDEXED_COPY
from app.services.graph_db.common.team_grant_role import TEAM_GRANT_ROLES
from app.services.graph_db.common.utils import (
    CONTAINER_INHERIT_MAX_DEPTH,
    ENTITY_CANDIDATE_SCAN_CAP,
    PERSON_ENTITY_TYPE,
    EntityCandidateRows,
    PermittedEntityRows,
    check_records_matching_ids,
    check_window_mode,
    people_param,
    person_query_ref,
    within_param,
)
from app.services.graph_db.entity_index_queries import (
    APP_STATUS_DELETING,
    ENTITY_FACETS_STATE_FIELD,
    ENTITY_INDEX_CANDIDATE_COLLECTIONS,
    ENTITY_INDEX_STATE_FIELD,
    ENTITY_INDEX_STATE_FIELDS,
    ENTITY_INDEX_SWEPT_AT_FIELD,
    entity_index_source,
)
from app.services.graph_db.postgres import access as access_sql
from app.services.graph_db.postgres import record_status
from app.services.graph_db.postgres.base import PgBase, _arango, _doc, _j
from app.services.graph_db.postgres.identity import user_doc_in
from app.services.graph_db.postgres.kg.reader import seeks

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from app.core.db import Tx

_C = CollectionNames
_ROLE_BATCH = 50      # candidates whose roles are read by one statement
_SCAN_BATCH = 25      # the most entities of one type whose candidates one statement reads: as many as keep its rows within one entity's cap (see _scan)
# entity type -> (edge collection from the record, the collections of the entity, how its org is matched)
_TARGETS: dict[str, tuple[str, tuple[str, ...], str]] = {
    EntityType.DEPARTMENT.value: (_C.BELONGS_TO_DEPARTMENT.value, (_C.DEPARTMENTS.value,), "none"),
    EntityType.CATEGORY.value: (_C.BELONGS_TO_CATEGORY.value, (_C.CATEGORIES.value,), "none"),
    EntityType.SUBCATEGORY.value: (_C.BELONGS_TO_CATEGORY.value, (_C.SUBCATEGORIES1.value, _C.SUBCATEGORIES2.value, _C.SUBCATEGORIES3.value), "none"),
    EntityType.TOPIC.value: (_C.BELONGS_TO_TOPIC.value, (_C.TOPICS.value,), "none"),
    EntityType.LANGUAGE.value: (_C.BELONGS_TO_LANGUAGE.value, (_C.LANGUAGES.value,), "none"),
    EntityType.NAMED_ENTITY.value: (_C.MENTIONS_ENTITY.value, (_C.NAMED_ENTITIES.value,), "none"),
    EntityType.RECORD_GROUP.value: (_C.BELONGS_TO.value, (_C.RECORD_GROUPS.value,), "org"),
    EntityType.ORGANIZATION.value: (_C.ENTITY_RELATIONS.value, (_C.ORGS.value,), "external"),
}
_FIELDS = ("recordName", "recordType", "connectorId", "virtualRecordId", "webUrl", "hideWeburl", "sourceLastModifiedTimestamp", "updatedAtTimestamp", "connectorName",
           "origin", "createdAtTimestamp", "sourceCreatedAtTimestamp", SOURCE_TIMESTAMP_ORIGIN_FIELD, "indexingStatus", HAS_INDEXED_COPY, "mimeType")
_KB = Connectors.KNOWLEDGE_BASE.value
_RETIRED = sorted(RETIRED_ROLES)


# A record a title may name: live, neither a placeholder nor internal (record r).
_PLAIN_RECORD = """AND r.doc->'isDeleted' IS DISTINCT FROM 'true'::jsonb AND r.doc->'isPlaceholder' IS DISTINCT FROM 'true'::jsonb
              AND r.doc->'isInternal' IS DISTINCT FROM 'true'::jsonb"""
# Every person clause of $3 (``people_param``) holds on record r: an entityRelations edge of the clause's types, in the type's direction, to one of the
# clause's user or person nodes of the org. Probed from the record, so a person with many edges costs nothing here.
_PEOPLE_FILTER = """AND NOT EXISTS (SELECT 1 FROM jsonb_to_recordset($3::jsonb) c("userIds" jsonb, "personIds" jsonb, "outTypes" jsonb, "inTypes" jsonb)
                WHERE NOT EXISTS (SELECT 1 FROM graph.edges e JOIN graph.nodes p ON p.org_id = e.org_id AND p.coll = e.to_coll AND p.id = e.to_id
                    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.from_coll = 'records' AND e.from_id = r.id
                      AND ((e.to_coll = 'users' AND e.to_id IN (SELECT jsonb_array_elements_text(c."userIds")))
                           OR (e.to_coll = 'person' AND e.to_id IN (SELECT jsonb_array_elements_text(c."personIds"))))
                      AND p.doc->>'orgId' = $1 AND e.doc->>'edgeType' IN (SELECT jsonb_array_elements_text(c."outTypes")))
                  AND NOT EXISTS (SELECT 1 FROM graph.edges e JOIN graph.nodes p ON p.org_id = e.org_id AND p.coll = e.from_coll AND p.id = e.from_id
                    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.to_coll = 'records' AND e.to_id = r.id
                      AND ((e.from_coll = 'users' AND e.from_id IN (SELECT jsonb_array_elements_text(c."userIds")))
                           OR (e.from_coll = 'person' AND e.from_id IN (SELECT jsonb_array_elements_text(c."personIds"))))
                      AND p.doc->>'orgId' = $1 AND e.doc->>'edgeType' IN (SELECT jsonb_array_elements_text(c."inTypes"))))"""

# Built once, here, from constants (the placeholders filled with ``str.replace``, as the other statements that share
# these filters are): no request value reaches a statement's text, every value is a bound $n. ``+`` would read as a
# statement built by formatting to the provider's statement guard.
# $1 org, $2 record ids, $3 people (``people_param``), $4 true.
_RECORD_IDS_MATCHING_SQL = """/* pipeshub:graph.get_record_ids_matching */ SELECT r.id FROM graph.nodes r
            WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = ANY($2::text[]) AND r.doc->>'orgId' = $1 AND $4::boolean
              <plain>
              <people>""".replace("<plain>", _PLAIN_RECORD).replace("<people>", _PEOPLE_FILTER)

def _bound(org_id: str) -> str:
    """The bound org, which ``org_id`` must be: another org's id is the caller's bug, never "matches nothing"."""
    org = current_org_id()
    if org_id != org:
        raise OrgMismatch("the asked org is not the bound org")
    return org


def _row(rid: str, doc: dict) -> dict:
    return {"_key": rid, **{f: doc.get(f) for f in _FIELDS}}


def _refs_by_type(refs: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Supported refs grouped by type, the first of a repeated one kept."""
    out: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[str, str]] = set()
    for ref in refs:
        rid, typ = ref.get("id"), ref.get("type")
        if not rid or (typ not in (EntityType.RECORD.value, PERSON_ENTITY_TYPE) and typ not in _TARGETS) or (typ, str(rid)) in seen:
            continue
        seen.add((typ, str(rid)))
        out.setdefault(typ, []).append({"id": str(rid), "connectorIds": [str(c) for c in ref.get("connectorIds") or []],
                                        **(person_query_ref(ref) if typ == PERSON_ENTITY_TYPE else {})})
    return out


# A person's candidate records, read from the person's edges. ``any_order`` (the first $6 in whatever order the index gives them) starts at the
# person's edges and stops at the limit, so it reads no more than it returns however many records the person has; ``by_key`` (id order, byte
# order, after the cursor $11, the first $6) applies the cursor and the order to the edges' ids, before any record is read, so the plan sorts the
# ids and reads records only until the limit. A record linked twice comes back once per link, which only shortens the window. The filters are the
# newest-first person scan's. $1 org, $2 org id, $3 connectors, $4 record types, $5 within, $6 limit, $7 user ids, $8 out types, $9 in types,
# $10 person ids, ($11 cursor).
#
# Estimates for an org that has just been bulk loaded are far too low (no statistics, or those of other orgs' rows), and the planner then drove the
# join from the records and re-read the person's edges once per record (4.6 million buffers for 2,000 records), or read the person's node and each
# record through an index on the org alone. So the shape leaves it no such choice, as far as SQL can: the edges are read by the person's id (a
# condition on one column, which the edge indexes (org, id, type) seek on, not an OR of two (collection, id) pairs); the person's node is read once,
# in a MATERIALIZED CTE, not per edge; each record is a LATERAL subquery that ``OFFSET 0`` keeps from being pulled up into the join, with the
# collection taken from the edge's column (the partial indexes of the records collection are not implied, so the primary key serves it), ``ORDER BY``
# the key ... ``LIMIT 1``. The by-key read sorts and cuts the person's edge ids first (a subquery that ``OFFSET 0`` keeps from being flattened), so the
# limit stops the record reads once $6 records PASS the filters. The bound is the person's edges (one id each, sorted), plus one record read per
# edge until $6 pass: a person whose records mostly fail the filters (another connector, not yet indexed) costs one primary-key read per such
# record (about 0.25 s and 360,000 buffers for 60,000 of them), because a filter on the record's document cannot be applied before it is read. ``test_person_any_order_plan`` reads the plan of every variant with no statistics, with other orgs' and with its own.
_RECORD_FILTER = """r.doc->>'orgId' = $2 AND coalesce((r.doc->>'isDeleted')::boolean, false) = false
                  AND (r.doc->>'indexingStatus' = 'COMPLETED' OR coalesce((r.doc->>'hasIndexedCopy')::boolean, false))
                  AND r.doc->>'connectorId' = ANY($3::text[]) AND ($4::text[] IS NULL OR r.doc->>'recordType' = ANY($4::text[]))
                  AND ($5::jsonb IS NULL OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements($5::jsonb) s WHERE NOT coalesce(
                    r.doc->>'connectorId' IN (SELECT jsonb_array_elements_text(s->'apps')) OR r.id IN (SELECT jsonb_array_elements_text(s->'records'))
                    OR EXISTS (SELECT 1 FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'records' AND b.from_id = r.id AND b.to_coll = 'recordGroups'
                                 AND b.to_id IN (SELECT jsonb_array_elements_text(s->'groups'))), false)))"""


def _person_edges(*, record_side: str, person_side: str, person_coll: str, ids: str, types: str, after: bool) -> str:
    """The edges of a person (``person_coll`` is a literal) to records, with the record on ``record_side`` ("from" or "to"): the edges of
    the person ids by the edge index, kept when the person is one of ``persons`` (read once, below), after the cursor with ``after``."""
    cursor = (f"\n                      AND ($11::text IS NULL OR e.{record_side}_id COLLATE \"C\" > $11::text COLLATE \"C\")") if after else ""
    return f"""SELECT e.{record_side}_id AS id, e.{record_side}_coll AS coll FROM graph.edges e
                    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.{record_side}_coll = 'records' AND e.{person_side}_coll = '{person_coll}'
                      AND e.{person_side}_id = ANY({ids}::text[]) AND e.{person_side}_id IN (SELECT id FROM persons WHERE coll = '{person_coll}')
                      AND e.doc->>'edgeType' = ANY({types}::text[]){cursor}"""


def _person_sql(tag: str, *, by_key: bool) -> str:
    edges = "\n                  UNION ALL ".join((
        _person_edges(record_side="from", person_side="to", person_coll="users", ids="$7", types="$8", after=by_key),
        _person_edges(record_side="from", person_side="to", person_coll="person", ids="$10", types="$8", after=by_key),
        _person_edges(record_side="to", person_side="from", person_coll="users", ids="$7", types="$9", after=by_key),
        _person_edges(record_side="to", person_side="from", person_coll="person", ids="$10", types="$9", after=by_key),
    ))
    persons = """persons AS MATERIALIZED (
                  SELECT p.coll, p.id FROM graph.nodes p
                    WHERE p.org_id = $1 AND p.coll = ANY(ARRAY['users', 'person']) AND p.id = ANY($7::text[] || $10::text[]) AND p.doc->>'orgId' = $2)"""
    record = f"""CROSS JOIN LATERAL (SELECT r.id, r.doc FROM graph.nodes r
                WHERE r.org_id = $1 AND r.coll = l.coll AND r.id = l.id AND {_RECORD_FILTER}
                ORDER BY r.org_id, r.coll, r.id LIMIT 1) r"""
    if by_key:
        # The edges' ids are read first and once (MATERIALIZED), cut by the cursor, then each record by its key in id order.
        return f"""/* pipeshub:graph.get_entity_candidate_records_{tag} */ WITH {persons},
                l AS MATERIALIZED ({edges})
                SELECT r.id, r.doc FROM (SELECT l.id, l.coll FROM l ORDER BY l.id COLLATE "C" OFFSET 0) l {record}
                ORDER BY l.id COLLATE "C" LIMIT $6"""
    return f"""/* pipeshub:graph.get_entity_candidate_records_{tag} */ WITH {persons}
                SELECT r.id, r.doc FROM ({edges}) l {record}
                LIMIT $6"""


# Written out, not built: test_row_security_index_use plans only the tagged statements it finds as string constants in the source, so a
# change that makes this read go past an index fails there. The assert below keeps it the text ``_person_sql`` builds.
_PERSON_ANY_ORDER_SQL = """/* pipeshub:graph.get_entity_candidate_records_person_any */ WITH persons AS MATERIALIZED (
                  SELECT p.coll, p.id FROM graph.nodes p
                    WHERE p.org_id = $1 AND p.coll = ANY(ARRAY['users', 'person']) AND p.id = ANY($7::text[] || $10::text[]) AND p.doc->>'orgId' = $2)
                SELECT r.id, r.doc FROM (SELECT e.from_id AS id, e.from_coll AS coll FROM graph.edges e
                    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.from_coll = 'records' AND e.to_coll = 'users'
                      AND e.to_id = ANY($7::text[]) AND e.to_id IN (SELECT id FROM persons WHERE coll = 'users')
                      AND e.doc->>'edgeType' = ANY($8::text[])
                  UNION ALL SELECT e.from_id AS id, e.from_coll AS coll FROM graph.edges e
                    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.from_coll = 'records' AND e.to_coll = 'person'
                      AND e.to_id = ANY($10::text[]) AND e.to_id IN (SELECT id FROM persons WHERE coll = 'person')
                      AND e.doc->>'edgeType' = ANY($8::text[])
                  UNION ALL SELECT e.to_id AS id, e.to_coll AS coll FROM graph.edges e
                    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.to_coll = 'records' AND e.from_coll = 'users'
                      AND e.from_id = ANY($7::text[]) AND e.from_id IN (SELECT id FROM persons WHERE coll = 'users')
                      AND e.doc->>'edgeType' = ANY($9::text[])
                  UNION ALL SELECT e.to_id AS id, e.to_coll AS coll FROM graph.edges e
                    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.to_coll = 'records' AND e.from_coll = 'person'
                      AND e.from_id = ANY($10::text[]) AND e.from_id IN (SELECT id FROM persons WHERE coll = 'person')
                      AND e.doc->>'edgeType' = ANY($9::text[])) l CROSS JOIN LATERAL (SELECT r.id, r.doc FROM graph.nodes r
                WHERE r.org_id = $1 AND r.coll = l.coll AND r.id = l.id AND r.doc->>'orgId' = $2 AND coalesce((r.doc->>'isDeleted')::boolean, false) = false
                  AND (r.doc->>'indexingStatus' = 'COMPLETED' OR coalesce((r.doc->>'hasIndexedCopy')::boolean, false))
                  AND r.doc->>'connectorId' = ANY($3::text[]) AND ($4::text[] IS NULL OR r.doc->>'recordType' = ANY($4::text[]))
                  AND ($5::jsonb IS NULL OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements($5::jsonb) s WHERE NOT coalesce(
                    r.doc->>'connectorId' IN (SELECT jsonb_array_elements_text(s->'apps')) OR r.id IN (SELECT jsonb_array_elements_text(s->'records'))
                    OR EXISTS (SELECT 1 FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'records' AND b.from_id = r.id AND b.to_coll = 'recordGroups'
                                 AND b.to_id IN (SELECT jsonb_array_elements_text(s->'groups'))), false)))
                ORDER BY r.org_id, r.coll, r.id LIMIT 1) r
                LIMIT $6"""
assert _PERSON_ANY_ORDER_SQL == _person_sql("person_any", by_key=False)
_PERSON_BY_KEY_SQL = _person_sql("person_by_key", by_key=True)
assert _PERSON_ANY_ORDER_SQL.count("$11") == 0 and _PERSON_BY_KEY_SQL.count("$11") == 8 and _PERSON_BY_KEY_SQL.count("CROSS JOIN LATERAL") == 1
assert _PERSON_ANY_ORDER_SQL.count("UNION ALL SELECT e.") == 3 and "l AS MATERIALIZED" in _PERSON_BY_KEY_SQL


# ``listed``: the same read over the records the Knowledge listing shows, indexed or not (no placeholder, no internal
# record), in place of the indexed ones.
_INDEXED_RECORD = "AND (r.doc->>'indexingStatus' = 'COMPLETED' OR coalesce((r.doc->>'hasIndexedCopy')::boolean, false))"
_LISTED_RECORD = ("AND r.doc->'isPlaceholder' IS DISTINCT FROM 'true'::jsonb "
                  "AND r.doc->'isInternal' IS DISTINCT FROM 'true'::jsonb")
def _listed_variant(sql: str, tag: str) -> str:
    """``sql`` read over the listing's records: the indexing gate (exactly once) swapped for the listing's rule, and the
    statement tag renamed. Fails at import if either text is no longer in ``sql``, never silently the indexed read."""
    marker = f"get_entity_candidate_records_{tag} */"
    if sql.count(_INDEXED_RECORD) != 1 or sql.count(marker) != 1:
        raise AssertionError(f"the {tag} statement no longer holds the indexing gate and its tag exactly once")
    listed = sql.replace(_INDEXED_RECORD, _LISTED_RECORD).replace(marker, f"get_entity_candidate_records_{tag}_listed */")
    assert listed != sql
    return listed


_PERSON_ANY_ORDER_LISTED_SQL = _listed_variant(_PERSON_ANY_ORDER_SQL, "person_any")
_PERSON_BY_KEY_LISTED_SQL = _listed_variant(_PERSON_BY_KEY_SQL, "person_by_key")


# A time range on record r, as a search holds one (``permissions._DATE_FILTER``), from one jsonb parameter ($W, ``_window_param``): ``ca``/``cb`` bound
# ``sourceCreatedAtTimestamp``, ``ua``/``ub`` ``sourceLastModifiedTimestamp``; ``u`` lets an upload pass a before-bound, ``d`` leaves uploads out. A missing
# timestamp fails every bound it is asked for.
_CREATED = "(CASE WHEN jsonb_typeof(r.doc->'sourceCreatedAtTimestamp') = 'number' THEN (r.doc->>'sourceCreatedAtTimestamp')::numeric END)"
_MODIFIED = "(CASE WHEN jsonb_typeof(r.doc->'sourceLastModifiedTimestamp') = 'number' THEN (r.doc->>'sourceLastModifiedTimestamp')::numeric END)"
_UPLOAD = "coalesce(r.doc->>'sourceTimestampOrigin', '') = 'upload'"
_WINDOW_FILTER = """AND (($W::jsonb->>'ca') IS NULL OR <created> >= ($W::jsonb->>'ca')::numeric)
                    AND (($W::jsonb->>'cb') IS NULL OR <created> <= ($W::jsonb->>'cb')::numeric OR (($W::jsonb->>'u')::boolean AND <upload>))
                    AND (($W::jsonb->>'ua') IS NULL OR <modified> >= ($W::jsonb->>'ua')::numeric)
                    AND (($W::jsonb->>'ub') IS NULL OR <modified> <= ($W::jsonb->>'ub')::numeric OR (($W::jsonb->>'u')::boolean AND <upload>))
                    AND (NOT ($W::jsonb->>'d')::boolean OR NOT <upload>)""".replace("<created>", _CREATED).replace("<modified>", _MODIFIED).replace("<upload>", _UPLOAD)
# Every candidate statement holds this once; the window goes right after it, before any cap, order or offset.
_WINDOW_ANCHOR = "AND ($4::text[] IS NULL OR r.doc->>'recordType' = ANY($4::text[]))"


def _windowed(sql: str, param: int) -> str:
    """``sql`` with the time range of parameter ``$param`` held on its candidates. Fails, never reads undated, if the anchor moved."""
    if sql.count(_WINDOW_ANCHOR) != 1 or f"${param}" in sql:
        raise AssertionError("the candidate statement no longer holds the record-type filter exactly once")
    return sql.replace(_WINDOW_ANCHOR, _WINDOW_ANCHOR + "\n                    " + _WINDOW_FILTER.replace("$W", f"${param}"))


def _window_param(time_range: Mapping[str, Any]) -> str:
    """The jsonb of ``_WINDOW_FILTER`` for a time range (the providers' ``source_*_ms`` keys)."""
    dated_only = bool(time_range.get(DATED_ONLY_TIME_RANGE_KEY)) and upload_times_undated()
    bounds = {"ca": "source_created_after_ms", "cb": "source_created_before_ms", "ua": "source_updated_after_ms", "ub": "source_updated_before_ms"}
    return _j({**{k: time_range[key] for k, key in bounds.items() if time_range.get(key) is not None},
               "u": upload_times_undated() and not dated_only, "d": dated_only})


# Each entity's page of candidate records, one entity type per statement: the type's edge, collections and org rule stay bound values, so
# the CASE on them folds and the scan starts at the entity's edges. $1 org, $2 org id, $3 each entity's connectors (a JSON array),
# $4 record types, $5 within, $6 upload times undated, $7 offset, $8 limit, $9 cap, $10 entity ids, $11 edge ('' for a record found by
# its own name), $12 the entity's collections, $13 how its org is matched.
_CANDIDATES_SQL = """/* pipeshub:graph.get_entity_candidate_records */ SELECT t.n, x.id, x.doc, x.scanned FROM (
                  SELECT u.n, u.id, ARRAY(SELECT jsonb_array_elements_text(u.conns::jsonb)) AS connector_ids
                  FROM unnest($10::text[], $3::text[]) WITH ORDINALITY AS u(id, conns, n)) t
                CROSS JOIN LATERAL (WITH s AS (SELECT r.id, r.doc FROM graph.nodes r
                  WHERE r.org_id = $1 AND r.coll = 'records' AND r.doc->>'orgId' = $2 AND coalesce((r.doc->>'isDeleted')::boolean, false) = false
                    AND ($11::text = '' OR r.doc->>'indexingStatus' = 'COMPLETED' OR coalesce((r.doc->>'hasIndexedCopy')::boolean, false))
                    AND r.doc->>'connectorId' = ANY(t.connector_ids) AND ($4::text[] IS NULL OR r.doc->>'recordType' = ANY($4::text[]))
                    AND ($5::jsonb IS NULL OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements($5::jsonb) s WHERE NOT coalesce(
                      r.doc->>'connectorId' IN (SELECT jsonb_array_elements_text(s->'apps')) OR r.id IN (SELECT jsonb_array_elements_text(s->'records'))
                      OR EXISTS (SELECT 1 FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'records' AND b.from_id = r.id AND b.to_coll = 'recordGroups'
                                   AND b.to_id IN (SELECT jsonb_array_elements_text(s->'groups'))), false)))
                    AND (CASE WHEN $11::text = '' THEN r.id = t.id AND $7::int = 0 ELSE r.id IN (SELECT e.from_id FROM graph.edges e
                           JOIN graph.nodes n ON n.org_id = e.org_id AND n.coll = e.to_coll AND n.id = e.to_id
                           WHERE e.org_id = $1 AND e.coll = $11::text AND e.from_coll = 'records' AND e.to_coll = ANY($12::text[]) AND e.to_id = t.id
                             AND ($13::text = 'none' OR ($13::text = 'org' AND n.doc->>'orgId' = $2)
                                  OR ($13::text = 'external' AND n.doc->>'isExternal' = 'true' AND n.doc->>'parentOrgId' = $2))) END)
                  ORDER BY r.id LIMIT $9),
                o AS (SELECT s.id, s.doc, row_number() OVER (ORDER BY CASE WHEN $6::boolean AND s.doc->>'sourceTimestampOrigin' = 'upload' THEN 0::float8
                    ELSE coalesce(CASE WHEN jsonb_typeof(s.doc->'sourceLastModifiedTimestamp') = 'number' THEN (s.doc->>'sourceLastModifiedTimestamp')::float8 END,
                                  CASE WHEN jsonb_typeof(s.doc->'updatedAtTimestamp') = 'number' THEN (s.doc->>'updatedAtTimestamp')::float8 END, 0) END DESC, s.id) AS ord FROM s)
                SELECT o.id, o.doc, o.ord, (SELECT count(*) FROM s) AS scanned FROM o WHERE o.ord > CASE WHEN $11::text = '' THEN 0 ELSE $7::int END AND o.ord <= CASE WHEN $11::text = '' THEN 1 ELSE $7::int + $8::int END
                UNION ALL SELECT NULL, NULL, 0, (SELECT count(*) FROM s) WHERE NOT EXISTS (SELECT 1 FROM o WHERE o.ord > CASE WHEN $11::text = '' THEN 0 ELSE $7::int END
                  AND o.ord <= CASE WHEN $11::text = '' THEN 1 ELSE $7::int + $8::int END) ORDER BY ord) x ORDER BY t.n, x.ord"""


# ``get_recent_record_keys``: the records a search may cite (as ``_CANDIDATES_SQL``: live, indexed or with an indexed copy, in the connectors and the
# selection), newest first, dated as ``graph.record_status`` dates them: by the source's time, else the platform's, else 0.
# $1 org, $2 connectors, $3 selection, $4 how many rows, $5 and $6 the date and the id of the row before the first.
_RECENT_CANDIDATE = """r.doc->>'orgId' = $1 AND coalesce((r.doc->>'isDeleted')::boolean, false) = false
        AND (r.doc->>'indexingStatus' = 'COMPLETED' OR coalesce((r.doc->>'hasIndexedCopy')::boolean, false)) AND r.doc->>'connectorId' = ANY($2::text[])
        AND ($3::jsonb IS NULL OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements($3::jsonb) s WHERE NOT coalesce(
          r.doc->>'connectorId' IN (SELECT jsonb_array_elements_text(s->'apps')) OR r.id IN (SELECT jsonb_array_elements_text(s->'records'))
          OR EXISTS (SELECT 1 FROM (SELECT e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.from_id >= r.id AND e.from_id <= r.id
              AND e.from_coll = 'records' AND e.to_coll = 'recordGroups' ORDER BY e.from_id OFFSET 0) b WHERE b.to_id IN (SELECT jsonb_array_elements_text(s->'groups'))), false)))"""
# The record of the id ``k.id``, by its key. Here and for the edges, a range of one id in the order of one index: under ``seeks`` only that index gives it, so no
# statistics (an org's rows are unknown to them until the next analyse) make the planner read every row of the org for each id instead.
_RECENT_KEYED = """(SELECT * FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.id >= k.id ORDER BY n.id LIMIT 1) r WHERE r.id = k.id"""
# The next rows of every status ($7) of every connector, merged: each arm is one range of record_status_listed, and only the rows that come first are looked
# up. ``candidate``: whether the row is one of the records asked for.
_RECENT_SQL = """/* pipeshub:graph.recent_record_keys */ SELECT k.id, k.at, c.held IS NOT NULL AS candidate FROM (
      SELECT t.id, t.updated_ms AS at FROM unnest($2::text[]) AS a(app) CROSS JOIN unnest($7::text[]) AS p(state) CROSS JOIN LATERAL (
        SELECT s.id, s.updated_ms FROM graph.record_status s WHERE s.org_id = $1 AND s.connector_id = a.app AND s.status = p.state
          AND s.updated_ms <= $5::bigint AND (s.updated_ms < $5::bigint OR s.id COLLATE "C" > $6::text)
        ORDER BY s.updated_ms DESC NULLS LAST, s.id COLLATE "C" LIMIT $4) t
      ORDER BY t.updated_ms DESC, t.id COLLATE "C" LIMIT $4) k
    LEFT JOIN LATERAL (SELECT true AS held FROM <keyed> AND <candidate>) c ON true
    ORDER BY k.at DESC, k.id COLLATE "C" """.replace("<keyed>", _RECENT_KEYED).replace("<candidate>", _RECENT_CANDIDATE)
# The same from the documents: every one of the org, or (``named``) those of the ids $8. $7: an upload's time counts as none, which the table does not know.
_RECENT_READ_SQL = """/* pipeshub:graph.recent_record_keys_read */ SELECT w.id, w.at FROM (
      SELECT r.id, CASE WHEN $7::boolean AND r.doc->>'sourceTimestampOrigin' = 'upload' THEN 0::bigint WHEN jsonb_typeof(d.at) <> 'number' THEN NULL
          WHEN d.at::numeric >= -9223372036854775808 AND d.at::numeric < 9223372036854775808 THEN trunc(d.at::numeric)::bigint END AS at
        FROM <records> CROSS JOIN LATERAL (SELECT coalesce(nullif(r.doc->'sourceLastModifiedTimestamp', 'null'), nullif(r.doc->'updatedAtTimestamp', 'null'), '0') AS at) d
        WHERE <candidate>) w
      WHERE w.at <= $5::bigint AND (w.at < $5::bigint OR w.id COLLATE "C" > $6::text) ORDER BY w.at DESC, w.id COLLATE "C" LIMIT $4""".replace("<candidate>", _RECENT_CANDIDATE)
_RECENT_NAMED_SQL = _RECENT_READ_SQL.replace("recent_record_keys_read */", "recent_record_keys_named */").replace(
    "<records>", "unnest($8::text[]) AS k(id) CROSS JOIN LATERAL (SELECT r.id, r.doc FROM <keyed>) r").replace("<keyed>", _RECENT_KEYED)
_RECENT_READ_SQL = _RECENT_READ_SQL.replace("<records>", "(SELECT r.id, r.doc FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records') r")
# The records of the groups $2, $3 at most.
_RECENT_MEMBERS_SQL = """/* pipeshub:graph.recent_record_keys_members */ SELECT m.from_id AS id FROM unnest($2::text[]) AS g(id) CROSS JOIN LATERAL (
      SELECT e.from_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.to_id >= g.id AND e.to_id <= g.id AND e.from_coll = 'records' AND e.to_coll = 'recordGroups'
      ORDER BY e.to_id LIMIT $3) m LIMIT $3"""
_RECENT_START = (2**63 - 1, "")      # before every row
_RECENT_WINDOW_MAX = 4000      # the most rows one statement looks up
_RECENT_NAMED_MAX = 10_000      # a selection of at most as many records is read by their keys
_STATUSES = record_schema["rule"]["properties"]["indexingStatus"]["enum"]      # all a stored record may have, the retired one of old records too


class EntityAccessMixin(PgBase):
    # ---- the records of an entity ------------------------------------------------------------------------------
    async def _scan(self, tx: Tx, org: str, org_id: str, typ: str, refs: list[dict], record_types: list[str] | None, within: list | None, offset: int, limit: int,
                    *, any_order: bool = False, by_key: bool = False, listed: bool = False, window: str | None = None) -> list[tuple[list, bool]]:
        """For each of ``refs`` (all of type ``typ``), in order: one page of the live records of the org that it links to, newest first, from at most ``ENTITY_CANDIDATE_SCAN_CAP`` found; whether the cap was reached.
        A record found by its own name is shown whether or not its content is indexed, the others only when it is. ``any_order``: the first ``limit`` candidates
        in no set order from offset 0, never capped (see ``get_permitted_entity_records``). ``listed``: the listing's records,
        indexed or not (``check_window_mode`` admits it only with a person ref in an any-order or by-key window). ``by_key``: the first ``limit``
        candidates in record id order after the ref's ``after``, never capped. ``window``: a ``_window_param`` the candidates are held to."""
        if typ == PERSON_ENTITY_TYPE:
            return [await self._scan_person(tx, org, org_id, ref, record_types, within, offset, limit, any_order=any_order, by_key=by_key, listed=listed,
                                            window=window) for ref in refs]
        edge, colls, scope = ("", (), "none") if typ == EntityType.RECORD.value else _TARGETS[typ]
        # In any order: the first ``limit`` by id, which reads every candidate but answers the same.
        # A record found by its own name is one row, read by its id.
        cap = limit if any_order else 1 if not edge else ENTITY_CANDIDATE_SCAN_CAP
        dated = (window,) if window is not None else ()
        pages: list[tuple[list, bool]] = []
        # the statement shares one statement timeout: it reads no more candidates than one entity's capped scan did on its own
        step = max(1, min(_SCAN_BATCH, ENTITY_CANDIDATE_SCAN_CAP // max(cap, 1)))
        for start in range(0, len(refs), step):
            batch = refs[start:start + step]
            found: list[list] = [[] for _ in batch]
            scanned = [0] * len(batch)
            for r in await tx.fetch(_windowed(_CANDIDATES_SQL, 14) if window is not None else _CANDIDATES_SQL, org, org_id, [_j(ref["connectorIds"]) for ref in batch], list(record_types) if record_types else None,
                                    _j(within) if within is not None else None, upload_times_undated(), offset, limit, cap,
                                    [ref["id"] for ref in batch], edge, list(colls), scope, *dated):
                scanned[r["n"] - 1] = int(r["scanned"] or 0)
                if r["id"]:
                    found[r["n"] - 1].append((r["id"], _doc(r["doc"])))
            pages.extend((page, not any_order and count >= ENTITY_CANDIDATE_SCAN_CAP) for page, count in zip(found, scanned, strict=True))
        return pages

    async def _scan_person(self, tx: Tx, org: str, org_id: str, ref: dict, record_types: list[str] | None, within: list | None, offset: int, limit: int,
                           *, any_order: bool, by_key: bool, listed: bool, window: str | None) -> tuple[list, bool]:
        """``_scan`` for one person ref."""
        held = (lambda sql, n: _windowed(sql, n)) if window is not None else (lambda sql, n: sql)
        dated = (window,) if window is not None else ()
        if by_key:
            rows = await tx.fetch(held(_PERSON_BY_KEY_LISTED_SQL if listed else _PERSON_BY_KEY_SQL, 12), org, org_id, ref["connectorIds"], list(record_types) if record_types else None,
                                  _j(within) if within is not None else None, limit, ref["userIds"], ref["outTypes"], ref["inTypes"], ref["personIds"],
                                  ref.get("after"), *dated)
            return [(r["id"], _doc(r["doc"])) for r in rows if r["id"]], False
        if any_order:
            rows = await tx.fetch(held(_PERSON_ANY_ORDER_LISTED_SQL if listed else _PERSON_ANY_ORDER_SQL, 11), org, org_id, ref["connectorIds"], list(record_types) if record_types else None,
                                  _j(within) if within is not None else None, limit, ref["userIds"], ref["outTypes"], ref["inTypes"], ref["personIds"], *dated)
            return [(r["id"], _doc(r["doc"])) for r in rows if r["id"]], False
        args = (org, org_id, ref["connectorIds"], list(record_types) if record_types else None, _j(within) if within is not None else None,
                upload_times_undated(), offset, limit, ENTITY_CANDIDATE_SCAN_CAP)
        rows = await tx.fetch(held("""/* pipeshub:graph.get_entity_candidate_records_person */ WITH s AS (SELECT r.id, r.doc FROM graph.nodes r
                  WHERE r.org_id = $1 AND r.coll = 'records' AND r.doc->>'orgId' = $2 AND coalesce((r.doc->>'isDeleted')::boolean, false) = false
                    AND (r.doc->>'indexingStatus' = 'COMPLETED' OR coalesce((r.doc->>'hasIndexedCopy')::boolean, false))
                    AND r.doc->>'connectorId' = ANY($3::text[]) AND ($4::text[] IS NULL OR r.doc->>'recordType' = ANY($4::text[]))
                    AND ($5::jsonb IS NULL OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements($5::jsonb) s WHERE NOT coalesce(
                      r.doc->>'connectorId' IN (SELECT jsonb_array_elements_text(s->'apps')) OR r.id IN (SELECT jsonb_array_elements_text(s->'records'))
                      OR EXISTS (SELECT 1 FROM graph.edges b WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'records' AND b.from_id = r.id AND b.to_coll = 'recordGroups'
                                   AND b.to_id IN (SELECT jsonb_array_elements_text(s->'groups'))), false)))
                    AND r.id IN (SELECT e.from_id FROM graph.edges e JOIN graph.nodes p ON p.org_id = e.org_id AND p.coll = e.to_coll AND p.id = e.to_id
                                   WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.from_coll = 'records'
                                     AND ((e.to_coll = 'users' AND e.to_id = ANY($10::text[])) OR (e.to_coll = 'person' AND e.to_id = ANY($13::text[])))
                                     AND p.doc->>'orgId' = $2 AND e.doc->>'edgeType' = ANY($11::text[])
                                 UNION SELECT e.to_id FROM graph.edges e JOIN graph.nodes p ON p.org_id = e.org_id AND p.coll = e.from_coll AND p.id = e.from_id
                                   WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.to_coll = 'records'
                                     AND ((e.from_coll = 'users' AND e.from_id = ANY($10::text[])) OR (e.from_coll = 'person' AND e.from_id = ANY($13::text[])))
                                     AND p.doc->>'orgId' = $2 AND e.doc->>'edgeType' = ANY($12::text[]))
                  ORDER BY r.id LIMIT $9),
                o AS (SELECT s.id, s.doc, row_number() OVER (ORDER BY CASE WHEN $6::boolean AND s.doc->>'sourceTimestampOrigin' = 'upload' THEN 0::float8
                    ELSE coalesce(CASE WHEN jsonb_typeof(s.doc->'sourceLastModifiedTimestamp') = 'number' THEN (s.doc->>'sourceLastModifiedTimestamp')::float8 END,
                                  CASE WHEN jsonb_typeof(s.doc->'updatedAtTimestamp') = 'number' THEN (s.doc->>'updatedAtTimestamp')::float8 END, 0) END DESC, s.id) AS ord FROM s)
                SELECT o.id, o.doc, o.ord, (SELECT count(*) FROM s) AS scanned FROM o WHERE o.ord > $7::int AND o.ord <= $7::int + $8::int
                UNION ALL SELECT NULL, NULL, 0, (SELECT count(*) FROM s) WHERE NOT EXISTS (SELECT 1 FROM o WHERE o.ord > $7::int AND o.ord <= $7::int + $8::int) ORDER BY ord""", 14),
                                  *args, ref["userIds"], ref["outTypes"], ref["inTypes"], ref["personIds"], *dated)
        found = [(r["id"], _doc(r["doc"])) for r in rows if r["id"]]
        return found, bool(rows) and int(rows[0]["scanned"] or 0) >= ENTITY_CANDIDATE_SCAN_CAP

    async def get_entity_candidate_records(self, refs: list[dict[str, Any]], org_id: str, *, record_types: list[str] | None = None, limit_per_entity: int = 20,
                                           offset: int = 0, transaction: str | None = None) -> dict[tuple[str, str], EntityCandidateRows]:
        """For each entity, up to ``limit_per_entity`` of the org's live, indexed records linked to it (one found by its own name: whether indexed or not),
        newest first, from ``offset``, in the connectors the ref names; ``capped`` when the scan stopped at ``ENTITY_CANDIDATE_SCAN_CAP``."""
        org = current_org_id()
        if not refs or not org_id:
            return {}
        by_type = _refs_by_type(refs)

        async def go(tx: Tx) -> dict[tuple[str, str], EntityCandidateRows]:   # every ref in one unit: a unit per ref cost a round trip set each
            results: dict[tuple[str, str], EntityCandidateRows] = {}
            for typ, typed in by_type.items():
                pages = await self._scan(tx, org, org_id, typ, typed, record_types, None, max(0, offset), max(1, limit_per_entity))
                for ref, (found, capped) in zip(typed, pages, strict=True):
                    results[(typ, ref["id"])] = EntityCandidateRows((_row(i, d) for i, d in found), capped=capped and typ != EntityType.RECORD.value)
            return results
        return await self._q(go, transaction) if by_type else {}

    async def get_recent_record_keys(self, org_id: str, *, connector_ids: list[str], limit: int, after: tuple[int, str] | None = None,
                                     within: list[dict[str, list[str]]] | None = None, timeout_seconds: float | None = None) -> list[CandidateKey]:
        """See :meth:`IGraphDBProvider.get_recent_record_keys`. A page is of one snapshot, however many reads it takes."""
        if not org_id or not connector_ids:
            return []
        org, limit = _bound(org_id), max(1, limit)
        apps, scopes, undated = sorted(set(connector_ids)), within_param(within), upload_times_undated()
        selection = _j(scopes) if scopes is not None else None

        async def named(tx: Tx) -> list[str] | None:
            """The records of a scope that takes no asked connector whole, when they are few: every record of the page is one of them."""
            for scope in scopes or ():
                if set(scope["apps"]).intersection(apps) or len(scope["records"]) > _RECENT_NAMED_MAX:
                    continue
                members = await tx.fetch(_RECENT_MEMBERS_SQL, org, scope["groups"], _RECENT_NAMED_MAX + 1) if scope["groups"] else []
                if len(members) <= _RECENT_NAMED_MAX:      # the rows, not the records: a record of two groups is two of them, and a cut list is not all of them
                    return sorted({*scope["records"], *(r["id"] for r in members)})
            return None

        async def go(tx: Tx) -> list[CandidateKey]:
            at, key = after or _RECENT_START
            async with seeks(tx):
                ids = await named(tx)
                if ids is not None:
                    return [CandidateKey(r["id"], r["at"]) for r in await tx.fetch(_RECENT_NAMED_SQL, org, apps, selection, limit, at, key, undated, ids)]
                keys: list[CandidateKey] = []
                size, whole = limit, not undated and await record_status.kept(tx, org)
                while whole:
                    rows = await tx.fetch(_RECENT_SQL, org, apps, selection, size, at, key, _STATUSES)
                    keys += [CandidateKey(r["id"], r["at"]) for r in rows if r["candidate"]]
                    if len(keys) >= limit or len(rows) < size:
                        return keys[:limit]
                    at, key = rows[-1]["at"], rows[-1]["id"]
                    size = max(size, min(size * 2, _RECENT_WINDOW_MAX))      # most rows were none of them: a connector that is not indexed yet
            return [CandidateKey(r["id"], r["at"]) for r in await tx.fetch(_RECENT_READ_SQL, org, apps, selection, limit, at, key, undated)]
        async with asyncio.timeout(timeout_seconds):
            return await self._q(go, None, isolation="repeatable_read", timeout_ms=max(1, int(timeout_seconds * 1000)) if timeout_seconds is not None else None)

    async def get_permitted_entity_records(self, refs: list[dict[str, Any]], org_id: str, user_key: str, *, app_level_connector_ids: list[str],
                                           record_types: list[str] | None = None, limit_per_entity: int = 20, offset: int = 0, window: int = 200,
                                           timeout_seconds: float | None = None, within: list[dict[str, list[str]]] | None = None,
                                           any_order: bool = False, by_key: bool = False, listed: bool = False,
                                           time_range: Mapping[str, Any] | None = None) -> dict[tuple[str, str], PermittedEntityRows]:
        """The window ``[offset, offset + window)`` of each entity's candidates, walked in order for up to ``limit_per_entity`` rows the user may read: one in a
        connector of ``app_level_connector_ids``, or one the user holds a permission role on. A user the graph does not know gets no rows. ``timeout_seconds`` is not applied."""
        check_window_mode(refs, offset=offset, any_order=any_order, by_key=by_key, listed=listed)
        org = current_org_id()
        if not refs or not org_id or not user_key:
            return {}
        limit, apps = max(1, limit_per_entity), set(app_level_connector_ids)
        scopes = within_param(within)
        dated = _window_param(time_range) if time_range else None
        by_type = _refs_by_type(refs)
        results: dict[tuple[str, str], PermittedEntityRows] = {(typ, ref["id"]): PermittedEntityRows() for typ, typed in by_type.items() for ref in typed}
        if not results:
            return results

        async def walk(tx: Tx, typ: str, found: list, *, capped: bool) -> PermittedEntityRows:
            hits = []
            roles: dict[str, Any] = {}
            # Python enumerate yields (0, x0), (1, x1), … in insertion
            # order, and `break` stops the walk immediately, so the
            # walk selects the first `limit` permitted rows by
            # construction — no post-hoc sort needed.
            for pos, (rid, doc) in enumerate(found):
                if doc.get("connectorId") not in apps and rid not in roles:      # the roles of the next candidates, as many as hits are still wanted (at most a batch): none is read past the limit
                    # every candidate may be a hit, an app-level one too: only the next ``limit - len(hits)`` of them can be read before the limit
                    ahead = [i for i, d in found[pos:pos + min(_ROLE_BATCH, limit - len(hits))] if d.get("connectorId") not in apps and i not in roles]
                    roles.update(await self._roles_on(tx, org, user_key, "records", ahead))
                if doc.get("connectorId") in apps or roles[rid]:
                    hits.append({"pos": pos, "row": _row(rid, doc)})
                    if len(hits) >= limit:
                        break
            return PermittedEntityRows.from_window(hits, limit=limit, window_size=len(found), capped=capped and typ != EntityType.RECORD.value)

        async def go(tx: Tx) -> dict[tuple[str, str], PermittedEntityRows] | None:   # every ref in one unit, the user read once
            if not await tx.fetchval("/* pipeshub:graph.get_permitted_entity_records_user */ SELECT count(*) FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND id = $2", org, user_key):
                return None
            out: dict[tuple[str, str], PermittedEntityRows] = {}
            for typ, typed in by_type.items():
                pages = await self._scan(tx, org, org_id, typ, typed, record_types, scopes, max(0, offset), max(1, window), any_order=any_order,
                                         by_key=by_key, listed=listed, window=dated)
                for ref, (found, capped) in zip(typed, pages, strict=True):
                    out[(typ, ref["id"])] = await walk(tx, typ, found, capped=capped)
            return out
        found = await self._q(go, None)
        return found if found is not None else results

    # ---- records a request's people admit ---------------------------------------------------------------------
    async def get_record_ids_matching(self, record_ids: Sequence[str], org_id: str, *, people: Sequence[dict[str, Any]] | None = None) -> frozenset[str]:
        """See ``IGraphDBProvider.get_record_ids_matching``. Raises ``OrgMismatch`` when ``org_id`` is not the bound org."""
        ids = check_records_matching_ids(record_ids)
        org = _bound(org_id)
        if not ids:
            return frozenset()
        rows = await self._q(lambda tx: tx.fetch(_RECORD_IDS_MATCHING_SQL, org, ids, _j(people_param(people)), True), None)
        return frozenset(str(r["id"]) for r in rows)

    # ---- what a user can reach ---------------------------------------------------------------------------------
    async def get_entity_access_context(self, user_id: str, org_id: str, source_ids: list[str] | None = None, transaction: str | None = None,
                                        exclude_app_ids: frozenset[str] = frozenset()) -> dict[str, Any] | None:
        """The apps and record groups the user can reach (None when the user is not in the graph): apps linked to the user, directly or through a team, collections
        shared with them or their team, and the connector of each source account they authenticated as; the record groups of the apps that are neither a collection nor
        app-level that they hold a grant on (their own, a group's or role's, their team's, the organization's; the source account's only in its connector), and what
        inherits from them (through record groups, from a group not hiding its children)."""
        org = current_org_id()
        if org_id == "" or (org_id is not None and org_id != org):     # as get_user_by_user_id: another org's user is no one here
            return None
        want, skip = list(source_ids or []), sorted(exclude_app_ids)

        async def go(tx: Tx) -> dict[str, Any] | None:
            # the user in the same unit as the reads below: each unit is four round trips, and this runs on every entity search
            user = await user_doc_in(tx, org, user_id)
            if not user:
                return None
            uk = user["id"]
            linked = await tx.fetch("""/* pipeshub:graph.get_entity_access_context_principals */ SELECT e.to_coll, e.to_id, e.doc->>'connectorId' AS cid FROM graph.edges e
                JOIN graph.nodes s ON s.org_id = e.org_id AND s.coll = e.to_coll AND s.id = e.to_id AND coalesce(s.doc->>'state', '') <> 'withdrawn'
                WHERE e.org_id = $1 AND e.coll = 'authenticatedAs' AND e.from_coll = 'users' AND e.from_id = $2 AND e.to_coll IN ('users', 'sourceAccounts')""", org, uk)
            principals = [("users", uk, None), *((r["to_coll"], r["to_id"], r["cid"]) for r in linked)]
            rows = await tx.fetch("""/* pipeshub:graph.get_entity_access_context_apps */ SELECT DISTINCT a.id, a.doc FROM graph.nodes a WHERE a.org_id = $1 AND $1 = $3 AND a.coll = 'apps' AND a.id IN (
                  SELECT e.to_id FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'userAppRelation' AND e.from_coll = 'users' AND e.from_id = $2 AND e.to_coll = 'apps'
                  UNION SELECT t.to_id FROM graph.edges p JOIN graph.nodes tm ON tm.org_id = p.org_id AND tm.coll = 'teams' AND tm.id = p.to_id
                    JOIN graph.edges t ON t.org_id = p.org_id AND t.coll = 'userAppRelation' AND t.from_coll = 'teams' AND t.from_id = tm.id AND t.to_coll = 'apps'
                    WHERE p.org_id = $1 AND p.coll = 'permission' AND p.from_coll = 'users' AND p.from_id = $2 AND p.to_coll = 'teams' AND p.doc->>'type' = 'USER'
                  UNION SELECT k.to_id FROM graph.edges k JOIN graph.nodes kb ON kb.org_id = k.org_id AND kb.coll = 'apps' AND kb.id = k.to_id AND kb.doc->>'type' = $4 AND kb.doc->>'orgId' = $3
                    WHERE k.org_id = $1 AND k.coll = 'permission' AND k.from_coll = 'users' AND k.from_id = $2 AND k.to_coll = 'apps' AND k.doc->>'type' = 'USER'
                      AND (CASE WHEN k.doc->>'role' = ANY($5::text[]) THEN 'READER' ELSE k.doc->>'role' END) = ANY($6::text[])
                  UNION SELECT g.to_id FROM graph.edges p JOIN graph.nodes tm ON tm.org_id = p.org_id AND tm.coll = 'teams' AND tm.id = p.to_id
                    JOIN graph.edges g ON g.org_id = p.org_id AND g.coll = 'permission' AND g.from_coll = 'teams' AND g.from_id = tm.id AND g.to_coll = 'apps' AND g.doc->>'type' = 'TEAM'
                    JOIN graph.nodes kb ON kb.org_id = g.org_id AND kb.coll = 'apps' AND kb.id = g.to_id AND kb.doc->>'type' = $4 AND kb.doc->>'orgId' = $3
                    WHERE p.org_id = $1 AND p.coll = 'permission' AND p.from_coll = 'users' AND p.from_id = $2 AND p.to_coll = 'teams' AND p.doc->>'type' = 'USER'
                  UNION SELECT unnest($7::text[])
                  UNION SELECT l.id FROM graph.nodes l WHERE l.org_id = $1 AND l.coll = 'apps' AND __L_OF_ORG__ AND l.doc->>'accessLimit' = '__LIMIT_ORG__')
                AND __A_OF_ORG__ AND ((__UNLIMITED__) OR __LIMIT_ADMITS__)
                AND ((cardinality($8::text[]) = 0 AND NOT coalesce((a.doc->>'isHidden')::boolean, false)) OR a.id = ANY($8::text[])) AND NOT a.id = ANY($9::text[]) AND __A_SERVED__ ORDER BY a.id""".replace(
                                      "__A_SERVED__", sql_app_served("a")).replace(       # only a connector the gate serves: hidden ones take no search slots
                                      "__LIMIT_ADMITS__", access_sql.limit_admits("a", "$1", "$10", "$2")).replace("__LIMIT_ORG__", AccessLimit.ORG.value).replace(    # limited: only whom the limit names; ORG, whatever edges exist
                                      "__L_OF_ORG__", access_sql.app_of_org("l", "$3")).replace("__UNLIMITED__", access_sql.app_unlimited("a", "$1", "$2")).replace("__A_OF_ORG__", access_sql.app_of_org("a", "$3")),
                                  org, uk, org_id, _KB, _RETIRED, list(TEAM_GRANT_ROLES), [cid for _, _, cid in principals if cid], want, skip, user_id)
            apps = [{"id": r["id"], **{k: _doc(r["doc"]).get(k) for k in ("name", "type", "permissionModel", "accessLimit")}} for r in rows]
            levels = [a["id"] for a in apps if (a["type"] or "") != _KB and not is_app_level(a)]
            seeds = await tx.fetch("""/* pipeshub:graph.get_entity_access_context_seeds */ WITH pr AS (SELECT * FROM unnest($3::text[], $4::text[], $7::text[]) AS p(uid, cid, ucoll)),
                reach AS (
                  SELECT e.to_id AS rg, pr.cid FROM pr JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'permission' AND e.from_coll = pr.ucoll AND e.from_id = pr.uid
                    AND e.to_coll = 'recordGroups' AND e.doc->>'type' = 'USER'
                  UNION ALL SELECT g.to_id, pr.cid FROM pr JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'permission' AND e.from_coll = pr.ucoll AND e.from_id = pr.uid
                    AND e.to_coll IN ('groups', 'roles') AND e.doc->>'type' = 'USER'
                    JOIN graph.nodes m ON m.org_id = e.org_id AND m.coll = e.to_coll AND m.id = e.to_id
                    JOIN graph.edges g ON g.org_id = $1 AND g.coll = 'permission' AND g.from_coll = e.to_coll AND g.from_id = m.id AND g.to_coll = 'recordGroups'
                  UNION ALL SELECT g.to_id, pr.cid FROM pr JOIN graph.edges e ON e.org_id = $1 AND e.coll = 'permission' AND e.from_coll = pr.ucoll AND e.from_id = pr.uid
                    AND e.to_coll = 'teams' AND e.doc->>'type' = 'USER'
                    JOIN graph.nodes m ON m.org_id = e.org_id AND m.coll = 'teams' AND m.id = e.to_id
                    JOIN graph.edges g ON g.org_id = $1 AND g.coll = 'permission' AND g.from_coll = 'teams' AND g.from_id = m.id AND g.to_coll = 'recordGroups' AND g.doc->>'type' = 'TEAM'
                  UNION ALL SELECT g.to_id, NULL FROM graph.edges b JOIN graph.nodes o ON o.org_id = b.org_id AND o.coll = 'organizations' AND o.id = b.to_id
                    JOIN graph.edges g ON g.org_id = $1 AND g.coll = 'permission' AND g.from_coll = 'organizations' AND g.from_id = o.id AND g.to_coll = 'recordGroups' AND g.doc->>'type' = 'ORG'
                    WHERE b.org_id = $1 AND b.coll = 'belongsTo' AND b.from_coll = 'users' AND b.from_id = $2 AND b.to_coll = 'organizations' AND b.doc->>'entityType' = 'ORGANIZATION')
                SELECT DISTINCT rg.id, coalesce((rg.doc->>'hideChildren')::boolean, false) AS hide, rg.doc->>'connectorId' AS cid FROM reach JOIN graph.nodes rg ON rg.org_id = $1 AND rg.coll = 'recordGroups' AND rg.id = reach.rg
                WHERE rg.doc->>'orgId' = $5 AND coalesce((rg.doc->>'isDeleted')::boolean, false) = false AND rg.doc->>'connectorId' = ANY($6::text[])
                  AND (reach.cid IS NULL OR rg.doc->>'connectorId' = reach.cid)""",
                                    org, uk, [p for _, p, _ in principals], [c for _, _, c in principals], org_id, levels, [k for k, _, _ in principals])
            roots = [r for r in seeds if not r["hide"]]
            # The walk stays inside each seed's connector.
            nested = await tx.fetch("""/* pipeshub:graph.get_entity_access_context_nested */ WITH RECURSIVE w(id, cid, depth) AS (
                  SELECT x, c, 0 FROM unnest($2::text[], $6::text[]) AS s(x, c)
                  UNION SELECT i.from_id, w.cid, w.depth + 1 FROM w JOIN graph.edges i ON i.org_id = $1 AND i.coll = 'inheritPermissions' AND i.to_coll = 'recordGroups' AND i.to_id = w.id
                    AND i.from_coll = 'recordGroups' JOIN graph.nodes c ON c.org_id = i.org_id AND c.coll = 'recordGroups' AND c.id = i.from_id AND c.doc->>'connectorId' = w.cid
                    WHERE w.depth < $3::int)
                SELECT DISTINCT c.id FROM w JOIN graph.nodes c ON c.org_id = $1 AND c.coll = 'recordGroups' AND c.id = w.id
                WHERE w.depth >= 1 AND c.doc->>'orgId' = $4 AND coalesce((c.doc->>'isDeleted')::boolean, false) = false AND c.doc->>'connectorId' = ANY($5::text[])""",
                                     org, [r["id"] for r in roots], CONTAINER_INHERIT_MAX_DEPTH, org_id, levels, [r["cid"] for r in roots])
            return {"user_key": uk, "apps": apps, "record_group_ids": sorted({r["id"] for r in seeds} | {r["id"] for r in nested})}
        # Planned each time (no generic_plan): one plan for any org reads every grant of a large org instead of the user's.
        return await self._q(go, transaction)

    # ---- the entity index --------------------------------------------------------------------------------------
    async def get_entity_index_candidate(self, collection: str, marker: str, *, sweep_before: int | None = None, transaction: str | None = None,
                                         state_field: str = ENTITY_INDEX_STATE_FIELD) -> dict | None:
        """One app (or organization) whose entity index is not at ``marker`` (an organization also when it was swept before ``sweep_before``); an app being deleted,
        and an external organization, never. The ambient org, or every org under a system context, in order."""
        if collection not in ENTITY_INDEX_CANDIDATE_COLLECTIONS:
            raise ValueError(f"{collection!r} does not carry entity index state")
        if state_field not in ENTITY_INDEX_STATE_FIELDS or (state_field == ENTITY_FACETS_STATE_FIELD and collection != "apps"):
            raise ValueError(f"{collection!r} does not carry {state_field!r}")
        errors: list[tuple[str, Exception]] = []
        for org_id in [None] if transaction else await self._sweep_orgs():
            with self._sweep(org_id, errors):
                org = current_org_id()
                row = await self._q(lambda tx, org=org: tx.fetchrow("""/* pipeshub:graph.get_entity_index_candidate */ SELECT n.doc FROM graph.nodes n
                    WHERE n.org_id = $1 AND n.coll = $2 AND (coalesce(n.doc->>$3, '') <> $4 OR ($5::bigint IS NOT NULL AND (n.doc->>$6 IS NULL OR n.doc->$6 < to_jsonb($5::bigint))))
                      AND (CASE WHEN $2 = 'apps' THEN coalesce(n.doc->>'status', '') <> $7 ELSE coalesce(n.doc->>'isExternal', 'false') <> 'true' END) ORDER BY n.id LIMIT 1""",
                                                              org, collection, state_field, marker, sweep_before, ENTITY_INDEX_SWEPT_AT_FIELD, APP_STATUS_DELETING), transaction)
                if row:
                    doc = _arango(_doc(row["doc"]), collection)
                    return {**doc, "orgId": org} if collection == "apps" else doc      # a legacy app with no orgId still names its org: the partition
        self._raise_failed(errors)
        return None

    async def page_entity_index_source(self, source: str, scope_id: str, after_key: str | None, limit: int, transaction: str | None = None) -> list[dict]:
        """One page, in key order after ``after_key``, of a source's rows in a scope (a connector, or an org): its ``_key``, name and the fields the source lists.
        An unknown source raises whatever the scope."""
        spec = entity_index_source(source)
        if not scope_id:
            return []
        org = current_org_id()
        if spec.scope_field != "connectorId" and scope_id != org:      # an org-scoped source is the ambient org's: another org's rows are not this org's to page
            raise OrgMismatch("the scope names an org other than the ambient org")
        n = max(1, int(limit))
        # A connector's records are read by the vetted page of graph_0006, in byte order (the keyset the connector's index keeps), whose statement is the same filter. The other
        # sources are paged by the primary key, which seeks (org_id, coll, id > after); an org's namedEntities can run to a million rows. shortcut: record groups scan their collection past other connectors' rows, add a vetted page when one org holds
        # hundreds of thousands of them.
        records = spec.collection == CollectionNames.RECORDS.value
        if records and 0 < len(scope_id) <= 200 and len(after_key or "") <= 200 and n <= 1000:
            rows = await self._q(lambda tx: tx.fetch("/* pipeshub:graph.records_page_by_connector_for_index */ SELECT node_id AS id, doc FROM graph.records_page_by_connector($1, $2, $3)",
                                                     scope_id, after_key or "", n), transaction)
        elif records:      # the vetted page's byte order, so a page after one of its keys is the next of the same sequence
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.page_entity_index_source_c */ SELECT n.id, n.doc FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = $2 AND n.doc->>$3 = $4
                  AND ($5::text IS NULL OR n.id COLLATE "C" > $5 COLLATE "C") ORDER BY n.id COLLATE "C" LIMIT $6""",
                                                 org, spec.collection, spec.scope_field, scope_id, after_key or None, n), transaction)
        else:
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.page_entity_index_source */ SELECT n.id, n.doc FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = $2 AND (n.doc->>$3 = $4 OR ($5::boolean AND n.doc->>$3 IS NULL))
                  AND (NOT $6::boolean OR (n.doc->>'normalizedName' IS NOT NULL AND n.doc->>'mergedInto' IS NULL))
                  AND NOT EXISTS (SELECT 1 FROM unnest($7::text[]) f WHERE n.doc->f IS DISTINCT FROM 'true'::jsonb)
                  AND ($8::text IS NULL OR n.id > $8) ORDER BY n.id LIMIT $9""",
                                                 org, spec.collection, spec.scope_field, scope_id, spec.include_global, spec.canonical_only, list(spec.required_true), after_key or None, n), transaction)
        return [self._index_row(spec, r["id"], _doc(r["doc"])) for r in rows]

    @staticmethod
    def _index_row(spec: Any, key: str, doc: dict) -> dict:  # noqa: ANN401
        name, fallback = doc.get(spec.name_field), doc.get(spec.name_fallback) if spec.name_fallback else None
        if spec.name_fallback:
            name = name if (str(name).strip() != "" if spec.blank_name_falls_back else name not in (None, "")) and name is not None else fallback
        return {"_key": key, "name": name, **{f: doc.get(f) for f in spec.fields}, **{f: doc.get(f) or [] for f in spec.list_fields}}

    async def stage_state_org_for_virtual_record(self, virtual_record_id: str) -> str | None:
        """The org a stage state of this virtual record names, or None: the ambient org's own, or the first org's under a system context. A stage state that names
        another org than the one it is stored in is not an answer."""
        errors: list[tuple[str, Exception]] = []
        for org_id in await self._sweep_orgs():
            with self._sweep(org_id, errors):
                org = current_org_id()
                row = await self._q(lambda tx, org=org: tx.fetchrow("""/* pipeshub:graph.stage_state_org_for_virtual_record */ SELECT n.doc->>'orgId' AS org FROM graph.nodes n
                    WHERE n.org_id = $1 AND n.coll = 'stageStates' AND n.doc->>'virtualRecordId' = $2 AND n.doc->>'orgId' = $1 ORDER BY n.id LIMIT 1""", org, virtual_record_id), None)
                if row:
                    return row["org"]
        self._raise_failed(errors)
        return None
