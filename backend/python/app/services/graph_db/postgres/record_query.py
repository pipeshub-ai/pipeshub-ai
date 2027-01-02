"""The record query on PostgreSQL (``docs/record-query.md``): the candidate scan, the rows of the admitted records, and which record types of a
connector carry which person role. The answers are those of ``Neo4jProvider``.

**The scan returns keys only** (a record id and the time it sorts by) and decides nothing about access. It starts from the ids of the narrowest condition (the
records a mention named, the edges of a person, an entity, a company or a linked record, a container's pages) and otherwise from the records of the asked types and
connectors that ``kg.records`` names. A start that names more than ``SEED_MAX`` records is no narrower than the organisation's records themselves, which are then read in
the order of their key. Wherever the ids come from, they only narrow: every condition is decided on the graph's own documents, in the same snapshot, so a start may name too
many records and must never leave one out. ``kg`` holds every record of a connector whose copy is finished as of the changes it has drained, so the records whose
changes still wait in its log are read beside it (:data:`_KG_WAITING`).

**Either is read in windows**, a statement each, because the query service ends any statement after 5 seconds. When the caller's time is nearly up the scan stops between two
windows and says so (``capped``): a count that stopped is then "at least", never an error and never silently short.

Statements are put together from the fixed texts of this module by which conditions a query has, as in the other two providers; every value is a bound parameter.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import uuid
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, EntityOrigin, EntityRelations
from app.config.constants.service_accounts import sql_not_a_service_account
from app.connectors.core.base.data_processor.chat_authors import (
    CHAT_AUTHORS_CLAIM_FIELD,
    CHAT_AUTHORS_CLAIM_TTL_MS,
    CHAT_AUTHORS_CLAIM_UNTIL_FIELD,
    CHAT_AUTHORS_COPIED_VERSION,
    CHAT_AUTHORS_COPIED_VERSIONS,
    CHAT_AUTHORS_CURSOR_FIELD,
    CHAT_AUTHORS_VERSION_FIELD,
)
from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    COMMENTER_EDGES_ROW_KEY,
    COMMENTERS_BACKFILLED_FIELD,
)
from app.connectors.core.base.data_processor.partial_marks import (
    AUTHORS_PARTIAL_FIELD,
    partial_mark,
)
from app.core.org_context import current_org_id
from app.models.entities import EntityType, RecordType
from app.models.source_dates import (
    SOURCE_TIMESTAMP_ORIGIN_FIELD,
    upload_times_undated,
)
from app.modules.retrieval.record_fields import (
    CHAT_TYPES,
    MAIL_FIELDS_NOT_ANSWERED,
    MAIL_LIST_CUT_AT,
    ORGANIZATION_EDGES,
    PERSON_EDGES,
    ROW_NODES,
    recipients_partial_stored,
)
from app.modules.retrieval.record_types import CONTENT_TYPES, family_type_sets
from app.services.graph_db.common.containment import containment_param, walk_containment
from app.services.graph_db.common.record_query_fragments import (
    SQL_RECORDS,
    Dialect,
    fragments_for,
    hierarchy_fragments_for,
    sql_edges_at,
    sql_node,
    stamp_prefix,
)
from app.services.graph_db.common.record_query_rows import (
    CLASSIFICATION_UNDECIDED,
    CLASSIFIED_ENTITY_TYPES,
    LINKED_PER_ROW,
    PUSHED_MAIL_TEXT,
    WALK_EDGES_PER_NODE,
    CandidateKey,
    RecordCandidates,
    WalkEdge,
    bounded_walk,
    classified_entities,
    mail_lists_guarded,
    matches_nothing,
    page_label_prune_for,
    pushed_list_property,
    pushed_mail_held,
    pushed_mail_properties,
    record_query_seed,
    walk_levels,
    with_walked_records,
)
from app.services.graph_db.common.record_visibility import (
    sql_live_record,
    sql_queryable_record,
)
from app.services.graph_db.common.utils import (
    PERSON_ENTITY_TYPE,
    ROLE_CARRIERS_ADDED_EDGE_TYPES,
    ROLE_CARRIERS_CLAIM_TTL_MS,
    ROLE_CARRIERS_PROBE_CLIENT_TIMEOUT_SECONDS,
    ROLE_CARRIERS_PROBE_TIMEOUT_SECONDS,
    role_carrier_edge_types,
    role_carriers_version,
    superseded_role_carriers_version,
    within_param,
)
from app.services.graph_db.interface.graph_db_provider import ACCESS_WALK_MAX_DEPTH
from app.services.graph_db.postgres.access import app_of_org
from app.services.graph_db.postgres.base import PgBase, _doc, _j, _timeout_ms
from app.services.graph_db.postgres.entity_access import _TARGETS, _bound
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.kg.listing import Params
from app.services.graph_db.postgres.kg.model import CODE_EPOCH
from app.services.graph_db.postgres.kg.reader import records_after
from app.utils import clock, error_class

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from app.core.db import Tx
    from app.modules.retrieval.entity_permissions import AdmittedIds
    from app.modules.retrieval.record_query.folded import RowFields
    from app.modules.retrieval.record_query.pushdown import (
        Pushdown,
        PushedAttribute,
        PushedFacts,
        PushedMail,
        PushedWalk,
    )
    from app.services.graph_db.common.record_query_rows import Seed

SEED_MAX = 100_000       # ids a scan starts from; past it the organisation's records are read instead
# Of those ids, or of the organisation's records, how many the first window reads, how many one reads at most, and the seconds one should take: the next is sized by how long
# the last took, so that on a disk that seeks for every record no statement comes near the 5 seconds it may run.
WINDOW_FIRST, WINDOW_MAX, WINDOW_SECONDS = 1_000, 25_000, 0.5
# Seconds of the caller's time left when the windows stop. The engine gives a scan two seconds more than its own deadline, so a scan that stops here ends at that deadline:
# earlier, the engine would ask again for a wider scan in what is left, which would read less.
RESERVE_SECONDS = 2.0
PAGE = 1000              # the largest page of the vetted reads of graph_0006 and graph_0044
KEY_MAX = 200            # and the longest key they take
# Every read is by a key, whatever the statistics say (a first sync writes most of the graph before they are taken): with these an index that gives the order a probe
# asks for is the only plan left (``sql_edges_at``).
_BY_KEY = {"enable_sort": "off", "enable_incremental_sort": "off", "enable_bitmapscan": "off", "enable_seqscan": "off", "jit": "off"}

_sql = fragments_for(Dialect.SQL)
_hierarchy = hierarchy_fragments_for(Dialect.SQL)
_PEOPLE = f"('{CollectionNames.USERS.value}', '{CollectionNames.PEOPLE.value}')"
# As the predicate of the index graph_0059 builds spells it, so that the planner reads the index.
_UNDECIDED = "coalesce(r.doc->>'extractionStatus', 'NOT_STARTED') IN (" + ", ".join(f"'{s}'" for s in CLASSIFICATION_UNDECIDED) + ")"


def _partially_marked(field: str) -> str:
    """The record's mark is not false: true, or absent, which reads as true (an older build's write, or a path that
    missed it). A filter on the question's own scan, which bounds it; no index of the mark could find an absent one."""
    return f"r.doc->'{partial_mark(field)}' IS DISTINCT FROM 'false'::jsonb"


# The type nodes that store a state category.
_CATEGORISED = f"('{CollectionNames.TICKETS.value}', '{CollectionNames.PROJECTS.value}', '{CollectionNames.PULLREQUESTS.value}')"


def _number(prop: str) -> str:
    return f"(CASE WHEN jsonb_typeof(r.doc->'{prop}') = 'number' THEN (r.doc->>'{prop}')::numeric END)"


def _sort_ts() -> str:
    """The entity candidate order's time of the record ``r``."""
    newest = f"coalesce({_number('sourceLastModifiedTimestamp')}, {_number('updatedAtTimestamp')}, 0)::float8"
    return f"CASE WHEN r.doc->>'{SOURCE_TIMESTAMP_ORIGIN_FIELD}' = 'upload' THEN 0 ELSE {newest} END" if upload_times_undated() else newest


# ---- the start of a scan: ids, at most $n of them --------------------------------------------------------------------------------------------------------
# The records at one end of the edges of the nodes $2; whether an edge is the asked one is the condition's to decide.
_EDGE_SEED = """/* pipeshub:graph.record_query_seed_edges */ SELECT e.id FROM unnest($2::text[]) AS q(id) CROSS JOIN LATERAL (SELECT x.from_id AS id FROM graph.edges x
    WHERE x.org_id = $1 AND x.coll = $3 AND x.to_id >= q.id AND x.to_id <= q.id AND x.from_coll = 'records' ORDER BY x.to_id OFFSET 0) e LIMIT $4"""
_PEOPLE_SEED = """/* pipeshub:graph.record_query_seed_people */ SELECT e.id FROM unnest($2::text[]) AS q(id) CROSS JOIN LATERAL (
    (SELECT x.from_id AS id FROM graph.edges x WHERE x.org_id = $1 AND x.coll = 'entityRelations' AND x.to_id >= q.id AND x.to_id <= q.id AND x.from_coll = 'records'
      AND ($3::text[] IS NULL OR x.ekey = ANY($3::text[])) ORDER BY x.to_id OFFSET 0)
    UNION ALL (SELECT x.to_id FROM graph.edges x WHERE x.org_id = $1 AND x.coll = 'entityRelations' AND x.from_id >= q.id AND x.from_id <= q.id AND x.to_coll = 'records'
      AND ($3::text[] IS NULL OR x.ekey = ANY($3::text[])) ORDER BY x.from_id OFFSET 0)) e LIMIT $4"""
_LINK_SEED = f"""/* pipeshub:graph.record_query_seed_links */ SELECT e.id FROM unnest($2::text[]) AS q(id) CROSS JOIN LATERAL (
    (SELECT x.from_id AS id {sql_edges_at('x', 'to', 'q.id', "x.from_coll = 'records'", links=True)})
    UNION ALL (SELECT x.to_id {sql_edges_at('x', 'from', 'q.id', "x.to_coll = 'records'", links=True)})) e LIMIT $3"""
# The records not classified yet, which no edge of classification reaches (index nodes_record_unclassified_c, graph_0059). In id order the primary key serves too, and
# then reads every record of the organisation to find the few that wait: ucs_basic order is the index's alone.
_UNDECIDED_SEED = f"""/* pipeshub:graph.record_query_seed_undecided */ SELECT r.id FROM graph.nodes r
    WHERE r.org_id = $1 AND r.coll = 'records' AND {_UNDECIDED} ORDER BY r.id COLLATE ucs_basic LIMIT $2"""
# The next page of each container group, by the vetted read: row-level security keeps a plain statement from the index on the group.
_GROUP_SEED = """/* pipeshub:graph.record_query_seed_groups */ SELECT g.id AS gid, p.node_id AS id FROM unnest($1::text[], $2::text[]) AS g(id, after)
    CROSS JOIN LATERAL graph.records_page_by_group(g.id, g.after, $3) p LIMIT $4"""
# The groups below the named ones, over the containment relations, as a selection is walked.
_GROUPS_BELOW = f"""/* pipeshub:graph.record_query_groups */ WITH RECURSIVE g(id, depth) AS (
      SELECT n.id, 0 FROM unnest($2::text[]) AS q(id) CROSS JOIN {sql_node('n', "(SELECT 'recordGroups'::text)", 'q.id')} WHERE n.doc->>'orgId' = $1 AND {sql_live_record('n')}
      UNION SELECT c.id, g.depth + 1 FROM g CROSS JOIN LATERAL (SELECT x.to_id, x.to_coll FROM graph.edges x WHERE x.org_id = $1 AND x.coll = 'nodeRelations'
          AND x.from_id >= g.id AND x.from_id <= g.id AND x.from_coll = 'recordGroups' AND x.to_coll = 'recordGroups' AND x.doc->>'relationshipType' = ANY($3::text[])
          ORDER BY x.from_id OFFSET 0) e CROSS JOIN {sql_node('c', 'e.to_coll', 'e.to_id')} WHERE g.depth < $4 AND {sql_live_record('c')})
    SELECT DISTINCT id FROM g"""

# The connectors whose copy in kg is finished and of this code's shape, as the Knowledge Hub listing asks it (``kh_listing.head``); verified or not, since only the
# structure is read here. Every index of the copy starts with the organisation: each read of it asks for an order that only the index of its key gives (``sql_edges_at``).
_KG_COPIED = """/* pipeshub:kg.record_query_copied */ SELECT k.sk FROM unnest($2::text[]) AS q(id)
    CROSS JOIN LATERAL (SELECT n.sk FROM kg.node_keys n WHERE n.org_id = $1 AND n.coll = 1 AND n.id >= q.id AND n.id <= q.id ORDER BY n.id OFFSET 0) k
    CROSS JOIN LATERAL (SELECT 1 FROM kg.projection_state s WHERE s.org_id = $1 AND s.app_sk = k.sk AND s.code_epoch = $3 AND s.backfill_cursor = 'done' OFFSET 0) s"""
# The records of the connectors (index records_types), and those of no connector: a record copied before its connector was there has none. The copy leaves a type it refuses
# empty: a connector with such a record is not read here at all (its ``code_epoch`` is 0), and of no connector they are among the rows, since only the document says the type.
_KG_SEED = """/* pipeshub:kg.record_query_seed */ SELECT x.id FROM (VALUES (false), (true)) AS f(folder) CROSS JOIN LATERAL (
    (SELECT r.id FROM unnest($2::bigint[]) AS a(sk) CROSS JOIN LATERAL (SELECT k.id FROM kg.records k WHERE k.org_id = $1 AND k.kind = 3 AND k.folder = f.folder AND k.app_sk = a.sk
      AND ($3::text[] IS NULL OR k.record_type = ANY($3::text[])) AND NOT k.deleted AND NOT k.placeholder AND NOT k.alien ORDER BY k.record_type OFFSET 0) r)
    UNION ALL (SELECT k.id FROM kg.records k WHERE k.org_id = $1 AND k.kind = 3 AND k.folder = f.folder AND k.app_sk IS NULL
      AND ($3::text[] IS NULL OR k.record_type = ANY($3::text[]) OR k.record_type IS NULL) AND NOT k.deleted AND NOT k.placeholder AND NOT k.alien
      ORDER BY k.app_sk, k.record_type OFFSET 0)) x LIMIT $4"""
# The records whose changes the drain has not taken yet, under the connector they are in (and the one they left).
_KG_WAITING = """/* pipeshub:kg.record_query_waiting */ SELECT substr(e, 3) AS id FROM unnest($2::text[]) AS q(id) CROSS JOIN LATERAL (SELECT c.ends FROM kg.graph_changes c
      WHERE c.org_id = $1 AND c.app_id >= q.id AND c.app_id <= q.id ORDER BY c.app_id OFFSET 0) w
    CROSS JOIN LATERAL unnest(w.ends) AS e WHERE e LIKE '3:%' LIMIT $3"""

# What a statement decides: each of the ids $2 by its key, or the organisation's records from the id $2 on, in the order of their key. Of those it reads $3 and gives the
# last one back undecided (``more``): the next window starts with it.
_BY_IDS = f"""/* pipeshub:graph.record_query_by_ids */ SELECT r.id, <newest> AS sort_ts, false AS more FROM unnest($2::text[]) AS q(id) CROSS JOIN {sql_node('r', SQL_RECORDS, 'q.id')}
    WHERE $3::int IS NULL AND <where> LIMIT $4"""
_IN_ORG = """/* pipeshub:graph.record_query_in_org */ SELECT r.id, <newest> AS sort_ts, r.n = $3 AS more FROM (
      SELECT n.org_id, n.id, n.doc, row_number() OVER (ORDER BY n.id) AS n FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.id >= $2 ORDER BY n.id LIMIT $3) r
    WHERE r.n = $3 OR (<where>) LIMIT $4"""


def _objects(scopes: list[dict[str, list[str]]]) -> str:
    """``within`` with each list as an object: a key of an object is found by a binary search, an element of an array by reading it."""
    return _j([{key: dict.fromkeys(ids, 1) for key, ids in scope.items()} for scope in scopes])


# ---- the conditions on a record r ------------------------------------------------------------------------------------------------------------------------
# A condition over an edge is probed from the record: a join would read the edges of every record of the window together, and may read every edge of the organisation.

def _edge_exists(near: str, collection: str, conditions: str, node: str = "") -> str:
    """The record ``r`` has an edge ``e`` of ``collection`` at whose ``near`` end it is, for which ``conditions`` hold. ``node``: an alias for the node at the other end."""
    far = "to" if near == "from" else "from"
    joined = f" CROSS JOIN {sql_node(node, f'e.{far}_coll', f'e.{far}_id')}" if node else ""
    return f"EXISTS (SELECT 1 {sql_edges_at('e', near, 'r.id', f'e.coll = {collection} AND {conditions}', joined=joined)})"


def _has_person(p: Params, ids: Sequence[str], types: Sequence[str] | None) -> str:
    """A person edge of one of ``types`` (any, when None) to one of ``ids``, whichever way it is stored."""
    who, typed = p.add(list(ids)), f" AND e.ekey = ANY({p.add(list(types))}::text[])" if types is not None else ""
    arms = [_edge_exists(near, "'entityRelations'", f"e.{far}_id = ANY({who}::text[]) AND e.{far}_coll IN {_PEOPLE}{typed} AND p.doc->>'orgId' = $1", "p")
            for near, far in (("from", "to"), ("to", "from"))]
    return f"({' OR '.join(arms)})"


def _has_organization(p: Params, ids: Sequence[str], types: Sequence[str] | None) -> str:
    who, typed = p.add(list(ids)), f" AND e.ekey = ANY({p.add(list(types))}::text[])" if types is not None else ""
    return _edge_exists("from", "'entityRelations'", f"e.to_id = ANY({who}::text[]) AND e.to_coll = 'organizations'{typed} AND o.doc->'isExternal' = 'true'::jsonb "
                        "AND o.doc->>'parentOrgId' = $1", "o")


def _has_link(p: Params, ids: Sequence[str], relation: str | None) -> str:
    others, kind = p.add(list(ids)), f" AND e.doc->>'relationshipType' = {p.add(relation)}" if relation is not None else ""
    arms = ["EXISTS (SELECT 1 " + sql_edges_at("e", near, "r.id", f"e.{far}_coll = 'records' AND e.{far}_id = ANY({others}::text[]){kind} AND lo.doc->>'orgId' = $1", links=True,
                                               joined=f" CROSS JOIN {sql_node('lo', f'e.{far}_coll', f'e.{far}_id')}") + ")" for near, far in (("from", "to"), ("to", "from"))]
    return f"({' OR '.join(arms)})"


def _has_entity(p: Params, entity_type: str, entity_id: str) -> str | None:
    """Record ``r`` is connected to the entity as ``get_entity_candidate_records`` connects it; None for a type it does not take."""
    if entity_type == EntityType.RECORD.value:
        return f"r.id = {p.add(entity_id)}"
    if entity_type == PERSON_ENTITY_TYPE:
        return _has_person(p, [entity_id], None)
    if entity_type == EntityType.ORGANIZATION.value:
        return _has_organization(p, [entity_id], None)
    if entity_type not in _TARGETS:
        return None
    edge, collections, scope = _TARGETS[entity_type]
    owned = " AND n.doc->>'orgId' = $1" if scope == "org" else ""
    return _edge_exists("from", p.add(edge), f"e.to_id = {p.add(entity_id)} AND e.to_coll = ANY({p.add(list(collections))}::text[]){owned}", "n")


def _attribute_kept(p: Params, entry: PushedAttribute) -> str:
    """Whether a record stays for one pushed attribute condition (``Pushdown.attributes``): only a miss its stored text proves is dropped."""
    source, needle = "coalesce(r.doc->>'sourceAttributes', '')", p.add(str(entry["needle"]))
    kept = [f"strpos({source}, {needle}) > 0", f"strpos(coalesce(r.doc->>'extractedAttributes', ''), {needle}) > 0"]
    if entry["values"]:
        kept[0] = f"({kept[0]} AND EXISTS (SELECT 1 FROM unnest({p.add([str(v) for v in entry['values']])}::text[]) AS v WHERE strpos(lower({source}), v) > 0))"
    if entry.get("chunk") is not None:
        kept.append(f"NOT {_sql.stamp_current('r', p.add(stamp_prefix(int(entry['chunk']))))}")
    return f"({' OR '.join(kept)})"


def _typed_misses(pushed: Pushdown, p: Params) -> str | None:
    """Record ``r`` has a type node that proves it a miss for a state category or a list; one with none stored, or no such node, is the evaluator's."""
    misses = [f"w.doc->>'stateCategory' IS NOT NULL AND NOT w.doc->>'stateCategory' = ANY({p.add(list(wanted))}::text[])" for wanted in pushed.get("state_categories", [])]
    # The type node a pushed ``lists`` entry reads: a ticket's, else a pull request's labels (the evaluator reads a ticket's first).
    tickets = CollectionNames.TICKETS.value
    has_ticket = _edge_exists("from", "'isOfType'", f"e.to_coll = '{tickets}'", "k")
    held = f"w.coll = '{tickets}' OR (w.coll = '{CollectionNames.PULLREQUESTS.value}' AND NOT {has_ticket})"
    listed = labelled = f"({held})"
    typed = _CATEGORISED
    lists = pushed.get("lists", [])
    if (pages := page_label_prune_for(pushed)) is not None:
        # A page's labels, where its connector stores them and it has no ticket or pull request node (whose labels win).
        webpages = CollectionNames.WEBPAGES.value
        has_work = _edge_exists("from", "'isOfType'", f"e.to_coll IN ('{tickets}', '{CollectionNames.PULLREQUESTS.value}')", "k")
        page = (f"(w.coll = '{webpages}' AND r.doc->>'connectorName' = ANY({p.add(pages[0])}::text[]) "
                f"AND r.doc->>'recordType' = ANY({p.add(pages[1])}::text[]) AND NOT {has_work} "
                # A CASE, not AND: PostgreSQL may cast before it checks the type, and a cast of a non-number fails the query.
                f"AND CASE WHEN jsonb_typeof(w.doc->'labelsReadAt') = 'number' "
                f"THEN (w.doc->>'labelsReadAt')::numeric >= {p.add(pages[2])} ELSE false END)")
        labelled = f"({held} OR {page})"
        typed = _CATEGORISED[:-1] + f", '{webpages}')"
    for entry in lists:
        prop = pushed_list_property(entry)
        stored, wanted = f"w.doc->'{prop}'", p.add([str(v).upper() for v in entry["values"]])
        holder = labelled if prop == "labels" else listed
        # A value outside printable ASCII is kept: its canonical form (NFC, Unicode case mapping) is not this comparison's.
        misses.append(f"{holder} AND jsonb_typeof({stored}) = 'array' AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements_text("
                      f"CASE WHEN jsonb_typeof({stored}) = 'array' THEN {stored} ELSE '[]' END) AS v "
                      f"WHERE v !~ '^[ -~]*$' OR upper(btrim(v) COLLATE \"C\") = ANY({wanted}::text[]))")
    if not misses:
        return None
    return _edge_exists("from", "'isOfType'", f"e.to_coll IN {typed} AND ({' OR '.join(f'({m})' for m in misses)})", "w")


def _mail_miss(p: Params, entry: PushedMail) -> str:
    """Whether the Mail node ``m`` is a known miss for one pushed ``mail`` entry: every property stored, none holding a
    wanted value (compared as JSON, so a boolean is never a string), no list among them at the writers' cut."""
    wanted = p.add(_j(list(entry["values"])))
    props = pushed_mail_properties(dict(entry))
    lists = mail_lists_guarded(props)
    arms: list[str] = []
    hits: list[str] = []
    for prop, is_list in props:
        stored = f"m.doc->'{prop}'"
        if is_list:
            hits.append(f"EXISTS (SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof({stored}) = 'array' THEN {stored} "
                        f"ELSE '[]' END) AS v WHERE {wanted}::jsonb @> jsonb_build_array(v))")
        else:
            arms.append(f"coalesce({stored}, 'null') <> 'null'" + (f" AND {stored} <> '\"\"'" if prop in PUSHED_MAIL_TEXT else ""))
            hits.append(f"{wanted}::jsonb @> jsonb_build_array({stored})")
    arms += [f"coalesce(m.doc->'{prop}', 'null') <> 'null' AND m.doc->'{prop}' <> '\"\"'"
             for prop in pushed_mail_held(dict(entry))]
    arms += [f"jsonb_typeof(m.doc->'{prop}') = 'array'" for prop in lists]
    if lists and recipients_partial_stored():
        arms.append("m.doc->'recipientsPartial' = 'false'::jsonb")
    cut = [f"jsonb_array_length(CASE WHEN jsonb_typeof(m.doc->'{prop}') = 'array' THEN m.doc->'{prop}' ELSE '[]' END) "
           f">= {int(MAIL_LIST_CUT_AT)}" for prop in lists]
    miss = f"{' AND '.join(arms)} AND NOT ({' OR '.join(hits)})"
    return f"({miss} AND NOT ({' OR '.join(cut)}))" if cut else f"({miss})"


def _mail_kept(p: Params, entries: Sequence[PushedMail]) -> str:
    """Record ``r`` stays unless its Mail node is a known miss for every one of ``entries`` (one entry, or the branches
    of an ``any_of``); a record of a connector that answers no mail field always stays."""
    misses = " AND ".join(_mail_miss(p, entry) for entry in entries)
    unanswered = p.add(sorted(MAIL_FIELDS_NOT_ANSWERED))
    held = _edge_exists("from", "'isOfType'", f"e.to_coll = '{CollectionNames.MAILS.value}' AND {misses}", "m")
    return f"(r.doc->>'connectorName' = ANY({unanswered}::text[]) OR NOT {held})"


def _conditions(pushed: Pushdown, p: Params, connector_ids: list[str], within: list[dict[str, list[str]]] | None, groups: list[str] | None) -> str | None:
    """Every condition of ``pushed`` on the record ``r``, as SQL; None when it names an entity type no record can be connected to. ``$1`` is the org. ``records`` is not
    one: a scan with it starts from those ids and no other."""
    where = [f"r.doc->>'connectorId' = ANY({p.add(connector_ids)}::text[])"]
    for key, prop in (("record_types", "recordType"), ("sources", "connectorName")):
        if key in pushed:
            where.append(f"r.doc->>'{prop}' = ANY({p.add(list(pushed[key]))}::text[])")  # type: ignore[literal-required]
    where.append(sql_queryable_record("r", "$1"))
    for key, prop in (("created", "sourceCreatedAtTimestamp"), ("updated", "sourceLastModifiedTimestamp")):
        start, end = ([*pushed.get(key, []), None, None])[:2]  # type: ignore[misc]
        for bound, compare in ((start, ">="), (end, "<=")):
            if bound is not None:
                # A record without the date stays a candidate: the evaluator counts it unknown, never a miss.
                where.append(f"(coalesce(r.doc->'{prop}', 'null') = 'null' OR {_number(prop)} {compare} {p.add(int(bound))}::bigint)")
    if groups is not None:
        where.append(f"r.doc->>'recordGroupId' = ANY({p.add(groups)}::text[])")
    if within is not None:
        where.append(f"""NOT EXISTS (SELECT 1 FROM jsonb_array_elements({p.add(_objects(within))}::jsonb) AS s WHERE NOT (coalesce(s->'apps' ? (r.doc->>'connectorId'), false)
            OR s->'records' ? r.id OR {_edge_exists('from', "'belongsTo'", "e.to_coll = 'recordGroups' AND s->'groups' ? e.to_id")}))""")
    where += [_has_person(p, person["ids"], person["edges"]) for person in pushed.get("people", [])]
    if role_types := sorted({t for types in pushed.get("role_missing", []) for t in types}):
        where.append(_sql.role_missing("r", p.add(role_types), "$1"))
    if pushed.get("partial_mark"):
        where.append(_partially_marked(pushed["partial_mark"]))
    where += [f"({_UNDECIDED} OR {_has_organization(p, ids, ORGANIZATION_EDGES)})" for ids in pushed.get("organizations", [])]
    where += [_has_link(p, link["ids"], link.get("relation")) for link in pushed.get("links", [])]
    for entity in pushed.get("entities", []):
        entity_type = str(entity.get("type") or "")
        held = _has_entity(p, entity_type, str(entity.get("id") or ""))
        if held is None:
            return None
        where.append(f"({_UNDECIDED} OR {held})" if entity_type in CLASSIFIED_ENTITY_TYPES else held)
    if (misses := _typed_misses(pushed, p)) is not None:
        where.append(f"NOT {misses}")
    where += [_mail_kept(p, [entry]) for entry in pushed.get("mail", [])]
    where += [_mail_kept(p, branches) for branches in pushed.get("any_mail", [])]
    where += [_attribute_kept(p, entry) for entry in pushed.get("attributes", [])]
    where += [f"({' OR '.join(_attribute_kept(p, entry) for entry in branches)})" for branches in pushed.get("any_attributes", [])]
    return "\n      AND ".join(where)


def _walk_level(spec: PushedWalk, frontier: list[str], limit: int, *, first: bool) -> tuple[str, list[Any]]:
    """One level of a walk: the records contained in ``frontier`` (at the ``first`` also the ones its links name), a row for each pair, and the arguments after the org."""
    found = f"p.id AS parent, c.id, c.doc->>'connectorId' AS connector FROM unnest($2::text[]) AS f(id) CROSS JOIN {sql_node('p', SQL_RECORDS, 'f.id')}"
    entered = f"p.doc->>'orgId' = $1 AND c.doc->>'orgId' = $1 AND {sql_live_record('c')} AND c.doc->>'recordType' = ANY($3::text[])"
    arms, args = [], [frontier, list(spec["record_types"]), limit]
    if not first or spec.get("root_children", True):
        args.append(walk_containment(spec))      # a pair holds one of these edges (the row with no ``ekey``), so it is one row
        contained = sql_edges_at("x", "from", "p.id", f"x.coll = 'nodeRelations' AND x.ekey = '' AND x.to_coll = 'records' AND x.doc->>'relationshipType' = ANY(${len(args) + 1}::text[])")
        arms.append(f"SELECT {found} CROSS JOIN LATERAL (SELECT x.to_id {contained}) e CROSS JOIN {sql_node('c', SQL_RECORDS, 'e.to_id')} WHERE {entered}")
    if first and spec["link_relations"]:
        args.append(list(spec["link_relations"]))
        hop = _hierarchy.walk_link_hop("p", "c", "lk", str(spec.get("link_direction") or "any"))
        arms.append(f"SELECT DISTINCT {found} {hop} WHERE lk.relation = ANY(${len(args) + 1}::text[]) AND {entered}")
    return f"/* pipeshub:graph.record_query_walk */ {' UNION '.join(arms)} LIMIT $4", args


# ---- the rows ---------------------------------------------------------------------------------------------------------------------------------------------
# The part of a row each type node fills: (collection, row key -> stored property).
_TYPED = {section: (collection.value, ROW_NODES[section]) for section, collection in {
    "ticket": CollectionNames.TICKETS, "project": CollectionNames.PROJECTS, "pullRequest": CollectionNames.PULLREQUESTS,
    "deal": CollectionNames.DEALS, "file": CollectionNames.FILES, "mail": CollectionNames.MAILS, "message": CollectionNames.MESSAGES,
    "webpage": CollectionNames.WEBPAGES}.items()}
_TYPED_COLLECTIONS = "(" + ", ".join(f"'{collection}'" for collection, _ in _TYPED.values()) + ")"
_RECORD = {"externalRecordId": "externalRecordId", "recordName": "recordName", "recordType": "recordType", "connectorName": "connectorName", "connectorId": "connectorId",
           "recordGroupId": "recordGroupId", "externalParentId": "externalParentId", "externalGroupId": "externalGroupId", "webUrl": "webUrl", "createdAt": "sourceCreatedAtTimestamp", "updatedAt": "sourceLastModifiedTimestamp", "version": "version",
           "sourceAttributes": "sourceAttributes", "extractedAttributes": "extractedAttributes", "valuesAsOf": "valuesAsOf", "sourceVersion": "sourceVersion",
           "contentState": "contentState", "extractionStatus": "extractionStatus", "indexingStatus": "indexingStatus", "hasIndexedCopy": "hasIndexedCopy",
           "virtualRecordId": "virtualRecordId", "contentRev": "contentRev", "mimeType": "mimeType", "sizeInBytes": "sizeInBytes", COMMENTER_COUNT_FIELD: COMMENTER_COUNT_FIELD,
           AUTHORS_PARTIAL_FIELD: AUTHORS_PARTIAL_FIELD}


def _whole_and_capped(select: str, decides: str | None, cap: str) -> str:
    """The linked nodes ``select`` finds, as a json array: those ``decides`` names whole, every other one up to ``cap``."""
    if decides is None:
        return f"(SELECT coalesce(jsonb_agg(to_jsonb(x)), '[]') FROM (SELECT * FROM ({select}) y LIMIT {cap}) x)"
    return (f"(SELECT coalesce(jsonb_agg(to_jsonb(x) - ARRAY['decides', 'others']) FILTER (WHERE x.decides OR x.others <= {cap}), '[]') FROM (SELECT y.*, {decides} AS decides, "
            f"count(*) FILTER (WHERE NOT ({decides})) OVER (ROWS UNBOUNDED PRECEDING) AS others FROM ({select}) y) x)")


def _person_edges_of_row(p: Params) -> str:
    """Everybody the record is linked to in a role, whichever way the edge is stored."""
    kinds = p.add(list(PERSON_EDGES))

    def arm(near: str, far: str) -> str:
        edges = sql_edges_at("e", near, "r.id", f"e.coll = 'entityRelations' AND e.{far}_coll IN {_PEOPLE} AND e.ekey = ANY({kinds}::text[]) AND n.doc->>'orgId' = $1",
                             joined=f" CROSS JOIN {sql_node('n', f'e.{far}_coll', f'e.{far}_id')}")
        return f"(SELECT e.ekey AS role, n.id, n.coll AS collection, n.doc->'fullName' AS name, n.doc->'email' AS email {edges})"
    return f"{arm('from', 'to')} UNION ALL {arm('to', 'from')}"


def _people_of_row(p: Params, facts: PushedFacts) -> str:
    edges = _person_edges_of_row(p)
    decides = []
    if facts.get("people"):
        decides.append(f"y.id = ANY({p.add(list(facts['people']))}::text[])")
    if facts.get("person_edges"):
        decides.append(f"y.role = ANY({p.add(list(facts['person_edges']))}::text[])")
    return _whole_and_capped(edges, " OR ".join(decides) or None, "$3")


def _organizations_of_row(p: Params, facts: PushedFacts) -> str:
    decides = None
    if facts.get("all_organizations"):
        decides = "true"
    elif facts.get("organizations"):
        decides = f"y.id = ANY({p.add(list(facts['organizations']))}::text[])"
    edges = sql_edges_at("e", "from", "r.id", f"e.coll = 'entityRelations' AND e.to_coll = 'organizations' AND e.ekey = ANY({p.add(list(ORGANIZATION_EDGES))}::text[]) "
                         "AND o.doc->'isExternal' = 'true'::jsonb AND o.doc->>'parentOrgId' = $1", joined=f" CROSS JOIN {sql_node('o', 'e.to_coll', 'e.to_id')}")
    return _whole_and_capped(f"SELECT o.id, o.doc->'name' AS name {edges}", decides, "$3")


def _links_of_row(p: Params, facts: PushedFacts) -> str:
    def arm(near: str, far: str) -> str:
        edges = sql_edges_at("e", near, "r.id", f"e.{far}_coll = 'records' AND lo.doc->>'orgId' = $1", links=True, joined=f" CROSS JOIN {sql_node('lo', f'e.{far}_coll', f'e.{far}_id')}")
        return f"(SELECT lo.id, e.doc->'relationshipType' AS relation {edges})"
    decides = f"y.id = ANY({p.add(list(facts['links']))}::text[])" if facts.get("links") else None
    return _whole_and_capped(f"{arm('from', 'to')} UNION ALL {arm('to', 'from')}", decides, "$3")


def _commenter_edges_of_row(p: Params) -> str:
    """How many of the record's commenter edges reach a person of the org, counted whole: the row's ``people`` are capped.

    Counted over a derived table: the edge read ends in the ``ORDER BY`` of its index, which beside an aggregate of the same
    ``SELECT`` PostgreSQL refuses (the column is neither grouped nor aggregated)."""
    edges = sql_edges_at("e", "from", "r.id", f"e.coll = 'entityRelations' AND e.to_coll IN {_PEOPLE} AND e.ekey = {p.add(EntityRelations.COMMENTED_BY.value)}::text AND n.doc->>'orgId' = $1",
                         joined=f" CROSS JOIN {sql_node('n', 'e.to_coll', 'e.to_id')}")
    return f"(SELECT count(*) FROM (SELECT 1 {edges}) c)"


# The kind and sharing of the record's root record group (a chat record's channel), by its key in the org. The key is taken first: row
# security keeps a condition on ``->>`` (not leakproof) out of the index, and every record group of the org would be read for each record.
_GROUPS = f"(SELECT '{CollectionNames.RECORD_GROUPS.value}'::text)"
_FROM_ITS_CHANNEL = f"FROM (SELECT r.doc->>'rootRecordGroupId' AS id OFFSET 0) k CROSS JOIN {sql_node('g', _GROUPS, 'k.id')}"
_CHANNEL_OF_ROW = f"(SELECT jsonb_build_object({', '.join(f"'{key}', g.doc->'{prop}'" for key, prop in ROW_NODES['channel'].items())}) {_FROM_ITS_CHANNEL})"


# What names an assignee on a ticket or a pull request, and the json values that name nobody.
_ASSIGNEE = ("assignee", "assigneeEmail", "assignee_source_id")
_NAMES_NOBODY = """ARRAY['null', '""', '[]', '{}', 'false', '0']::jsonb[]"""


def _assignee_stated_of_row() -> str:
    """``assigneeStated`` as ``_row`` tells it: of the record's ticket, else of its pull request; null when it has neither."""
    ticket, pull = CollectionNames.TICKETS.value, CollectionNames.PULLREQUESTS.value
    named = " OR ".join(f"coalesce(w.doc->'{name}', 'null') <> ALL({_NAMES_NOBODY})" for name in _ASSIGNEE)
    edges = sql_edges_at("e", "from", "r.id", f"e.coll = 'isOfType' AND e.to_coll IN ('{ticket}', '{pull}')", joined=f" CROSS JOIN {sql_node('w', 'e.to_coll', 'e.to_id')}")
    return f"(SELECT s.named FROM (SELECT w.coll, {named} AS named {edges}) s ORDER BY s.coll = '{ticket}' DESC LIMIT 1)"


def _combination(p: Params, facts: PushedFacts, fields: RowFields) -> tuple[str, str]:
    """The values of ``fields`` the record ``r`` holds, as one json array in the order ``RowFields.named`` reads, and the ``FROM`` item its type nodes come from."""
    def values(doc: str, properties: Sequence[str]) -> str:
        return f"jsonb_build_array({', '.join(f'{doc}->{p.add(name)}::text' for name in properties)})"

    held, joined = [values("r.doc", fields.record_properties)], ""
    nodes = {section: _TYPED[section][0] for section in fields.sections if section != "channel"}
    if nodes:
        of_each = " ".join(f"WHEN '{collection}' THEN {values('w.doc', fields.section_properties(section))}" for section, collection in nodes.items())
        kinds = ", ".join(f"'{collection}'" for collection in nodes.values())
        edges = sql_edges_at("e", "from", "r.id", f"e.coll = 'isOfType' AND e.to_coll IN ({kinds})", joined=f" CROSS JOIN {sql_node('w', 'e.to_coll', 'e.to_id')}")
        joined = f" CROSS JOIN LATERAL (SELECT jsonb_object_agg(t.coll, t.held) AS nodes FROM (SELECT w.coll, CASE w.coll {of_each} END AS held {edges}) t) typed"
    held += [f"(SELECT {values('g.doc', fields.section_properties(section))} {_FROM_ITS_CHANNEL})" if section == "channel" else f"typed.nodes->'{nodes[section]}'"
             for section in fields.sections]
    if fields.commenter_edges:
        held.append(_commenter_edges_of_row(p))
    if fields.assignee_stated:
        held.append(_assignee_stated_of_row())
    if fields.attached_file:
        held.append(_ATTACHED_FILE_OF_ROW)
    if fields.person:
        decides = f"y.id = ANY({p.add(list(facts.get('people') or ()))}::text[]) OR y.role = ANY({p.add(list(facts.get('person_edges') or ()))}::text[])"
        person = ", ".join(f"y.{name}" for name in fields.person)
        held.append(f"(SELECT coalesce(jsonb_agg(jsonb_build_array({person}) ORDER BY y.role, y.id), '[]') FROM ({_person_edges_of_row(p)}) y WHERE {decides})")
    return f"jsonb_build_array({', '.join(held)})", joined


# Whether a chat record has a live file record stored as its attachment; false for any other type (a mail's attached
# file is no chat file). The types are a code constant, so they are spelled into the statement. A CASE, not AND:
# PostgreSQL does not promise to test the type before it runs the subquery.
_ATTACHED_FILE_OF_ROW = ("(CASE WHEN r.doc->>'recordType' IN (" + ", ".join(f"'{t}'" for t in sorted(CHAT_TYPES)) + ") THEN EXISTS (SELECT 1 " + sql_edges_at(
    "x", "from", "r.id",
    f"x.coll = 'nodeRelations' AND x.ekey = '' AND x.to_coll = 'records' AND x.doc->>'relationshipType' = 'ATTACHMENT' AND {sql_live_record('f')}",
    joined=f" CROSS JOIN {sql_node('f', 'x.to_coll', 'x.to_id')}") + ") ELSE false END)")


def _row(record_id: str, doc: dict[str, Any], typed: dict[str, Any]) -> dict[str, Any]:
    row = {"_key": record_id, **{key: doc.get(prop) for key, prop in _RECORD.items()}}
    for part, (collection, properties) in _TYPED.items():
        node = typed.get(collection)
        row[part] = None if node is None else {key: node.get(prop) for key, prop in properties.items()}
    work = typed.get(CollectionNames.TICKETS.value) or typed.get(CollectionNames.PULLREQUESTS.value)
    row["assigneeStated"] = None if work is None else any(work.get(prop) for prop in _ASSIGNEE)
    return row


# ---- role carriers ----------------------------------------------------------------------------------------------------------------------------------------
# A graph copied from Neo4j brings its pairs as a property each (``roleCarrier:RECORD_TYPE:EDGE_TYPE``); this store writes the list.
_CARRIER_PREFIX = "roleCarrier:"
_NOW_MS = "(extract(epoch FROM clock_timestamp()) * 1000)::bigint"
_CARRIERS = f"""/* pipeshub:graph.get_role_carriers */ SELECT a.id, a.doc FROM graph.nodes a WHERE a.org_id = $1 AND a.coll = 'apps' AND a.id = ANY($2::text[]) AND {app_of_org('a', '$1')}"""
# The pairs $2 (a record id each) and $3 (its edge type) bring that their connectors do not hold yet. A record that is not there names no connector: no edge is written for it.
_NEW_CARRIERS = f"""/* pipeshub:graph.new_role_carriers */ SELECT a.id, array_agg(DISTINCT x.pair ORDER BY x.pair) AS pairs FROM (
      SELECT DISTINCT r.doc->>'connectorId' AS app, (r.doc->>'recordType') || ':' || q.edge AS pair FROM unnest($2::text[], $3::text[]) AS q(rid, edge)
      CROSS JOIN {sql_node('r', SQL_RECORDS, 'q.rid')}) x
    CROSS JOIN {sql_node('a', "(SELECT 'apps'::text)", 'x.app')}
    WHERE x.pair IS NOT NULL AND NOT coalesce(a.doc->'roleCarriers' ? x.pair, false) GROUP BY a.id ORDER BY a.id"""


def _with_pairs(pairs: str) -> str:
    """The document of the app ``n`` with the pairs of the text[] ``pairs`` added to its list. Built from the row the update holds: a writer that waited for another one's
    commit adds to what that one wrote."""
    return (f"jsonb_set(n.doc, '{{roleCarriers}}', (SELECT coalesce(jsonb_agg(DISTINCT v ORDER BY v), '[]') FROM (SELECT jsonb_array_elements_text("
            f"CASE WHEN jsonb_typeof(n.doc->'roleCarriers') = 'array' THEN n.doc->'roleCarriers' ELSE '[]' END) AS v UNION SELECT unnest({pairs}::text[])) u))")


_ADD_CARRIERS = f"""/* pipeshub:graph.add_role_carriers */ UPDATE graph.nodes n SET doc = {_with_pairs('$3')} WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = $2"""
# The app's row is locked before its claim is read, so two processes that claim at once do not both read it as free.
_CLAIM_CARRIERS = f"""/* pipeshub:graph.claim_role_carriers */ WITH a AS (SELECT n.id, n.doc FROM graph.nodes n
      WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = $2 AND {app_of_org('n', '$1')} FOR UPDATE),
    s AS (SELECT a.id, coalesce(a.doc->>'roleCarriersVersion' = $4, false) AS done, (a.doc->>'roleCarriersClaim' IS NULL OR a.doc->>'roleCarriersClaim' = $3
        OR coalesce((a.doc->>'roleCarriersClaimUntil')::numeric, 0) <= {_NOW_MS}) AS free,
        CASE WHEN a.doc->>'roleCarriersScan' = $4 THEN a.doc->>'roleCarriersAfter' END AS after, a.doc->>'roleCarriersVersion' AS stored FROM a),
    w AS (UPDATE graph.nodes n SET doc = n.doc || jsonb_build_object('roleCarriersClaim', $3::text, 'roleCarriersClaimUntil', {_NOW_MS} + $5::bigint)
      FROM s WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = s.id AND s.free AND NOT s.done RETURNING 1)
    SELECT s.done, s.free, s.after, s.stored FROM s"""
_PAGE_CARRIERS = f"""/* pipeshub:graph.page_role_carriers */ SELECT DISTINCT (r.doc->>'recordType') || ':' || e.ekey AS pair FROM unnest($2::text[]) AS q(id)
    CROSS JOIN {sql_node('r', SQL_RECORDS, 'q.id')}
    CROSS JOIN LATERAL ((SELECT x.ekey {sql_edges_at('x', 'from', 'r.id', f"x.coll = 'entityRelations' AND x.to_coll IN {_PEOPLE}")})
      UNION ALL (SELECT x.ekey {sql_edges_at('x', 'to', 'r.id', f"x.coll = 'entityRelations' AND x.from_coll IN {_PEOPLE}")})) e
    WHERE r.doc->>'orgId' = $1 AND e.ekey = ANY($3::text[]) AND r.doc->>'recordType' IS NOT NULL"""
# The page's pairs are true whoever read them, but only the claim's owner writes, and the cursor only moves forward: a page another run has passed leaves it where it is.
_ADVANCE_CARRIERS = f"""/* pipeshub:graph.advance_role_carriers */ WITH a AS (SELECT n.id, n.doc FROM graph.nodes n
      WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = $2 AND {app_of_org('n', '$1')} FOR UPDATE),
    s AS (SELECT a.id, coalesce(a.doc->>'roleCarriersClaim' = $3 AND (a.doc->>'roleCarriersClaimUntil')::numeric > {_NOW_MS}, false) AS mine,
        ($7::boolean OR a.doc->>'roleCarriersScan' IS DISTINCT FROM $4 OR a.doc->>'roleCarriersAfter' IS NULL
          OR (a.doc->>'roleCarriersAfter') COLLATE "C" < $8::text COLLATE "C") AS forward FROM a),
    w AS (UPDATE graph.nodes n SET doc = CASE WHEN NOT s.forward THEN {_with_pairs('$6')}
        WHEN $7::boolean THEN ({_with_pairs('$6')} || jsonb_build_object('roleCarriersScan', $4::text, 'roleCarriersVersion', $4::text))
          - ARRAY['roleCarriersAfter', 'roleCarriersClaim', 'roleCarriersClaimUntil']
        ELSE {_with_pairs('$6')} || jsonb_build_object('roleCarriersScan', $4::text, 'roleCarriersAfter', $8::text, 'roleCarriersClaimUntil', {_NOW_MS} + $5::bigint) END
      FROM s WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = s.id AND s.mine RETURNING 1)
    SELECT s.mine, s.forward FROM s"""

# Every pair an edge of $3's types gives the connector $2's records, in one statement: the probe that carries a set exact under the version before those types forward.
_PROBE_CARRIERS = f"""/* pipeshub:graph.probe_role_carriers */ SELECT DISTINCT (r.doc->>'recordType') || ':' || e.ekey AS pair FROM graph.nodes r
    CROSS JOIN LATERAL ((SELECT x.ekey {sql_edges_at('x', 'from', 'r.id', f"x.coll = 'entityRelations' AND x.to_coll IN {_PEOPLE} AND x.ekey = ANY($3::text[])")})
      UNION ALL (SELECT x.ekey {sql_edges_at('x', 'to', 'r.id', f"x.coll = 'entityRelations' AND x.from_coll IN {_PEOPLE} AND x.ekey = ANY($3::text[])")})) e
    WHERE r.org_id = $1 AND r.coll = 'records' AND r.doc->>'connectorId' = $2 AND r.doc->>'orgId' = $1 AND r.doc->>'recordType' IS NOT NULL"""
# Only while this process still holds the claim and the set is still the one exact under $5 with no page under way: the probe's pairs ($6) join it, and it is exact for $4.
_CARRY_CARRIERS = f"""/* pipeshub:graph.carry_role_carriers */ WITH a AS (SELECT n.id, n.doc FROM graph.nodes n
      WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = $2 AND {app_of_org('n', '$1')} FOR UPDATE),
    s AS (SELECT a.id, coalesce(a.doc->>'roleCarriersClaim' = $3 AND (a.doc->>'roleCarriersClaimUntil')::numeric > {_NOW_MS}
        AND a.doc->>'roleCarriersVersion' = $5 AND a.doc->>'roleCarriersAfter' IS NULL, false) AS mine FROM a),
    w AS (UPDATE graph.nodes n SET doc = ({_with_pairs('$6')} || jsonb_build_object('roleCarriersScan', $4::text, 'roleCarriersVersion', $4::text))
          - ARRAY['roleCarriersAfter', 'roleCarriersClaim', 'roleCarriersClaimUntil']
      FROM s WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = s.id AND s.mine RETURNING 1)
    SELECT s.mine FROM s"""
_STAMPS = f"""/* pipeshub:graph.get_commenter_backfill_stamps */ SELECT a.id, a.doc FROM graph.nodes a WHERE a.org_id = $1 AND a.coll = 'apps' AND a.id = ANY($2::text[]) AND {app_of_org('a', '$1')}"""

_CHAT_STAMPS = f"""/* pipeshub:graph.get_chat_author_stamps */ SELECT a.id, a.doc FROM graph.nodes a
    WHERE a.org_id = $1 AND a.coll = 'apps' AND a.id = ANY($2::text[]) AND {app_of_org('a', '$1')}"""
# The app's row is locked before its claim is read, so two processes that claim at once do not both read it as free.
_CLAIM_CHAT_AUTHORS = f"""/* pipeshub:graph.claim_chat_authors */ WITH a AS (SELECT n.id, n.doc FROM graph.nodes n
      WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = $2 AND {app_of_org('n', '$1')} FOR UPDATE),
    s AS (SELECT a.id, coalesce(a.doc->>'{CHAT_AUTHORS_VERSION_FIELD}' = ANY($4::text[]), false) AS done,
        (a.doc->>'{CHAT_AUTHORS_CLAIM_FIELD}' IS NULL OR a.doc->>'{CHAT_AUTHORS_CLAIM_FIELD}' = $3
          OR coalesce((a.doc->>'{CHAT_AUTHORS_CLAIM_UNTIL_FIELD}')::numeric, 0) <= {_NOW_MS}) AS free,
        a.doc->>'{CHAT_AUTHORS_CURSOR_FIELD}' AS after FROM a),
    w AS (UPDATE graph.nodes n SET doc = n.doc || jsonb_build_object('{CHAT_AUTHORS_CLAIM_FIELD}', $3::text, '{CHAT_AUTHORS_CLAIM_UNTIL_FIELD}', {_NOW_MS} + $5::bigint)
      FROM s WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = s.id AND s.free AND NOT s.done RETURNING 1)
    SELECT s.done, s.free, s.after FROM s"""
# Both read a page of ids by primary key. The collection is a subselect, as in ``sql_node``: a constant lets the planner, on the statistics of a first
# sync, take a partial index of the records led by the org alone and read every record of the org for each page.
# The page's chat records, locked in id order in a statement of their own (as the connector's writer locks a record before its edges), so the next
# statement reads the author edges a save that waited for them committed.
_LOCK_CHAT_RECORDS = f"""/* pipeshub:graph.lock_chat_records */ SELECT n.id FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = {SQL_RECORDS} AND n.id = ANY($2::text[])
    AND n.doc->>'recordType' = $3 ORDER BY n.id FOR NO KEY UPDATE"""
# Of a page of the connector's records (by the vetted read of them, ``records_after``), the first chat record no write has marked.
_UNMARKED_CHAT_RECORDS = f"""/* pipeshub:graph.unmarked_chat_records */ SELECT n.id FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = {SQL_RECORDS} AND n.id = ANY($2::text[])
    AND n.doc->>'recordType' = $3 AND NOT (n.doc ? '{AUTHORS_PARTIAL_FIELD}') LIMIT 1"""


def _a_person(edge: str) -> str:
    """The user node at ``edge``'s from end is in the org and is no service account: the connector's writer links only people as authors."""
    return (f"EXISTS (SELECT 1 FROM graph.nodes u WHERE u.org_id = $1 AND u.coll = {edge}.from_coll AND u.id = {edge}.from_id "
            f"AND {sql_not_a_service_account('u.doc')})")


# Of those, the ones with no author edge to a user or person and at least one member involved in them, except one the writer settled
# (``authorsPartial`` false): it has every author edge it can have, and an app's burst has none.
_BARE_CHAT_RECORDS = f"""/* pipeshub:graph.bare_chat_records */ SELECT r.id FROM unnest($2::text[]) AS q(id)
    CROSS JOIN {sql_node('r', SQL_RECORDS, 'q.id')}
    WHERE r.doc->>'orgId' = $1 AND r.doc->>'recordType' = $3 AND coalesce(r.doc->>'{AUTHORS_PARTIAL_FIELD}', '') <> 'false'
      AND NOT EXISTS (SELECT 1 {sql_edges_at('x', 'from', 'r.id', f"x.coll = 'entityRelations' AND x.to_coll IN {_PEOPLE} AND x.ekey = $4")})
      AND EXISTS (SELECT 1 {sql_edges_at('i', 'to', 'r.id', f"i.coll = 'entityRelations' AND i.from_coll = '{CollectionNames.USERS.value}' AND i.ekey = $5 AND {_a_person('i')}")})
    ORDER BY r.id"""
# Each member involved in a bare record becomes its author, with the edge the connector's writer would write.
_COPY_CHAT_AUTHORS = f"""/* pipeshub:graph.copy_chat_authors */ WITH c AS (INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
    SELECT $1, 'entityRelations', 'records', r.id, i.from_coll, i.from_id, $4, jsonb_strip_nulls(jsonb_build_object('edgeType', $4::text, 'origin', $6::text,
        'source', r.doc->'connectorId', 'createdAtTimestamp', {_NOW_MS}, 'updatedAtTimestamp', {_NOW_MS}, 'sourceTimestamp', r.doc->'sourceCreatedAtTimestamp'))
    FROM unnest($2::text[]) AS q(id)
    CROSS JOIN {sql_node('r', SQL_RECORDS, 'q.id')}
    CROSS JOIN LATERAL (SELECT ie.from_coll, ie.from_id {sql_edges_at('ie', 'to', 'r.id', f"ie.coll = 'entityRelations' AND ie.from_coll = '{CollectionNames.USERS.value}' AND ie.ekey = $5")}) i
    WHERE r.doc->>'orgId' = $1 AND r.doc->>'recordType' = $3
      AND {_a_person('i')}
    ORDER BY r.id, i.from_id
    ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO NOTHING RETURNING 1)
    SELECT count(*) AS added FROM c"""
# Only while this process holds the claim: the cursor moves to the page's last record, or on a short page the version is stamped and the claim let go.
_ADVANCE_CHAT_AUTHORS = f"""/* pipeshub:graph.advance_chat_authors */ WITH a AS (SELECT n.id, n.doc FROM graph.nodes n
      WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = $2 AND {app_of_org('n', '$1')} FOR UPDATE),
    s AS (SELECT a.id, coalesce(a.doc->>'{CHAT_AUTHORS_CLAIM_FIELD}' = $3 AND (a.doc->>'{CHAT_AUTHORS_CLAIM_UNTIL_FIELD}')::numeric > {_NOW_MS}, false) AS mine FROM a),
    w AS (UPDATE graph.nodes n SET doc = CASE WHEN $6::boolean
          THEN (n.doc || jsonb_build_object('{CHAT_AUTHORS_VERSION_FIELD}', $4::int))
            - ARRAY['{CHAT_AUTHORS_CURSOR_FIELD}', '{CHAT_AUTHORS_CLAIM_FIELD}', '{CHAT_AUTHORS_CLAIM_UNTIL_FIELD}']
          ELSE n.doc || jsonb_build_object('{CHAT_AUTHORS_CURSOR_FIELD}', $7::text, '{CHAT_AUTHORS_CLAIM_UNTIL_FIELD}', {_NOW_MS} + $5::bigint) END
      FROM s WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = s.id AND s.mine RETURNING 1)
    SELECT s.mine FROM s"""


class _ClaimLost(Exception):
    """The chat-author page's claim ran out before its last statement: the unit rolls back, so nothing of the page is kept."""


async def _read(tx: Tx, statement: str, *args: Any) -> list[Any]:  # noqa: ANN401
    """The rows of a statement put together from this module's texts, whose every value is one of ``args``. A guard that reads the source sees only its pieces: the statements
    are read whole, as they are sent, in ``record_query_statements.py`` of the unit tests."""
    return await tx.fetch(statement, *args)


async def _first(tx: Tx, statement: str, *args: Any) -> Any:  # noqa: ANN401
    return next(iter(await _read(tx, statement, *args)), None)


def _over(stop_at: float | None) -> bool:
    """Whether the time of a scan is up. Asked between two statements of whatever may take many: one that is started is read to its end."""
    return stop_at is not None and clock.monotonic() >= stop_at


def _next_window(size: int, seconds: float) -> int:
    """How many records the window after one of ``size`` that took ``seconds`` reads: at most four times as many, and a tenth at least."""
    return max(1, min(WINDOW_MAX, int(size * min(4.0, max(0.1, WINDOW_SECONDS / max(seconds, 0.001))))))


async def _note_role_carriers(tx: Tx, org: str, probes: Sequence[Mapping[str, str]]) -> None:
    """Add the record-type and role pairs ``probes`` (``role_carrier_probes``) bring to their connectors, in the unit that is about to write the edges and before it does. One read
    of what is new (the common answer is nothing, and then no connector's row is touched), then exactly those pairs."""
    if not probes:
        return
    for new in await _read(tx, _NEW_CARRIERS, org, [p["rid"] for p in probes], [p["edge"] for p in probes]):
        await _read(tx, _ADD_CARRIERS, org, new["id"], new["pairs"])


class RecordQueryMixin(PgBase):
    # ---- the scan ---------------------------------------------------------------------------------------------------------------------------------------
    async def get_record_query_candidates(
        self, org_id: str, *, connector_ids: list[str], pushdown: Pushdown, scan_cap: int = 20_000, timeout_seconds: float | None = None,
        within: list[dict[str, list[str]]] | None = None,
    ) -> RecordCandidates:
        """See :meth:`IGraphDBProvider.get_record_query_candidates`. A scan whose time runs out between two windows answers ``capped`` with what it read."""
        org, cap = _bound(org_id) if org_id else current_org_id(), max(1, scan_cap)      # no org bound raises, whatever is asked
        if not org_id or not connector_ids or matches_nothing(pushdown):
            return RecordCandidates()
        stop_at = None if timeout_seconds is None else clock.monotonic() + max(0.0, timeout_seconds - RESERVE_SECONDS)

        async def go(tx: Tx) -> RecordCandidates:
            pushed, walk, walk_capped = pushdown, (), False
            if "walk" in pushed:
                walk, walk_capped = await self._record_query_walk(tx, org, pushed, cap, stop_at)
                if not walk:
                    return RecordCandidates(walk_capped=walk_capped)
                pushed = with_walked_records(pushed, walk)
            keys, capped = await self._record_query_scan(tx, org, pushed, sorted(set(connector_ids)), within_param(within), cap, stop_at)
            return RecordCandidates(keys, capped=capped, walk=walk, walk_capped=walk_capped)
        # One snapshot for the start, the log beside it and every window; each statement planned for its own values, or a list of ids is compared one by one.
        return await self._q(go, None, isolation="repeatable_read", timeout_ms=_timeout_ms(timeout_seconds), custom_plan=True, settings=_BY_KEY)

    async def _record_query_scan(self, tx: Tx, org: str, pushed: Pushdown, connector_ids: list[str], within: list[dict[str, list[str]]] | None, cap: int,
                                 stop_at: float | None) -> tuple[list[CandidateKey], bool]:
        groups = await self._container_groups(tx, org, pushed)
        ids = await self._seed_ids(tx, org, pushed, connector_ids, groups, stop_at)
        p = Params([org, None, None, None])
        where = _conditions(pushed, p, connector_ids, within, groups)
        if where is None:
            return [], False
        sql = (_IN_ORG if ids is None else _BY_IDS).replace("<newest>", _sort_ts()).replace("<where>", where)
        found: dict[str, int] = {}
        after, start, size = "", 0, WINDOW_FIRST
        while True:
            began = clock.monotonic()
            p.values[1:3] = (after, size + 1) if ids is None else (ids[start:start + size], None)
            p.values[3] = cap + 2 - len(found)      # one more than the cap, and the row the next window starts with
            rows, start = await _read(tx, sql, *p.values), start + size
            found.update((r["id"], int(r["sort_ts"] or 0)) for r in rows if not r["more"])
            after = next((r["id"] for r in reversed(rows) if r["more"]), None) if ids is None else None
            left = after is not None if ids is None else start < len(ids)
            capped = left and _over(stop_at)
            if not left or capped or len(found) > cap:
                break
            size = _next_window(size, clock.monotonic() - began)
        keys = sorted((CandidateKey(i, ts) for i, ts in found.items()), key=lambda k: (-k.sort_ts, k.id))
        return keys[:cap], capped or len(keys) > cap

    async def _container_groups(self, tx: Tx, org: str, pushed: Pushdown) -> list[str] | None:
        """The groups whose records every container condition admits: the named ones and those below them. None without such a condition."""
        if "containers" not in pushed:
            return None
        clauses = []
        for named in pushed["containers"]:
            below = await _read(tx, _GROUPS_BELOW, org, list(named), containment_param(), ACCESS_WALK_MAX_DEPTH)
            clauses.append({*named, *(r["id"] for r in below)})
        return sorted(set.intersection(*clauses))

    async def _seed_ids(self, tx: Tx, org: str, pushed: Pushdown, connector_ids: list[str], groups: list[str] | None, stop_at: float | None) -> list[str] | None:
        """Ids that hold every candidate, or None when no condition names at most ``SEED_MAX`` of them, or not in the time there is."""
        if pushed.get("records"):
            return sorted(set.intersection(*(set(ids) for ids in pushed["records"])))
        ids = await self._condition_ids(tx, org, pushed, record_query_seed(pushed), groups, stop_at)
        return ids if ids is not None or _over(stop_at) else await self._copied_ids(tx, org, connector_ids, pushed.get("record_types"))

    async def _condition_ids(self, tx: Tx, org: str, pushed: Pushdown, seed: Seed, groups: list[str] | None, stop_at: float | None) -> list[str] | None:
        most = SEED_MAX + 1
        rows: Iterable[Any] | None = None
        if seed.key == "entities":
            entity_type, entity_id = str(seed.entry.get("type") or ""), str(seed.entry.get("id") or "")
            if entity_type == EntityType.RECORD.value:
                return [entity_id]
            if entity_type == PERSON_ENTITY_TYPE:
                rows = await tx.fetch(_PEOPLE_SEED, org, [entity_id], None, most)
            elif entity_type in _TARGETS:
                rows = await tx.fetch(_EDGE_SEED, org, [entity_id], _TARGETS[entity_type][0], most)
            else:
                return []
        elif seed.key == "organizations":
            rows = await tx.fetch(_EDGE_SEED, org, list(seed.entry), CollectionNames.ENTITY_RELATIONS.value, most)
        elif seed.key == "people":
            rows = await tx.fetch(_PEOPLE_SEED, org, list(seed.entry["ids"]), list(seed.entry["edges"]), most)
        elif seed.key == "links":
            rows = await _read(tx, _LINK_SEED, org, list(seed.entry["ids"]), most)
        elif seed.key == "containers":
            return await self._group_ids(tx, groups or [], stop_at)
        if rows is None:
            return None
        if seed.with_pending and len(rows) < most:
            rows = [*rows, *await _read(tx, _UNDECIDED_SEED, org, most)]
        return sorted({r["id"] for r in rows}) if len(rows) <= SEED_MAX else None

    async def _group_ids(self, tx: Tx, groups: list[str], stop_at: float | None) -> list[str] | None:
        """The records of the containers, page by page; None when there are more than ``SEED_MAX`` or than time allows, or a key is longer than a page takes. A part of them is no
        start: a record it lacks would be missing from the answer without a word, where the scan of the organisation's records says how far it came."""
        if any(not 0 < len(g) <= KEY_MAX for g in groups):
            return None
        found: set[str] = set()
        after = dict.fromkeys(groups, "")
        while after:
            rows = await tx.fetch(_GROUP_SEED, list(after), list(after.values()), PAGE, SEED_MAX + 1 - len(found))
            pages: dict[str, list[str]] = {}
            for r in rows:
                pages.setdefault(r["gid"], []).append(r["id"])
            found.update(r["id"] for r in rows)
            if len(found) > SEED_MAX:
                return None
            after = {g: ids[-1] for g, ids in pages.items() if len(ids) == PAGE}      # in the function's order, which is the database's and not Python's
            if after and (_over(stop_at) or any(len(i) > KEY_MAX for i in after.values())):
                return None
        return sorted(found)

    async def _copied_ids(self, tx: Tx, org: str, connector_ids: list[str], record_types: Sequence[str] | None) -> list[str] | None:
        """The connectors' records of these types as ``kg`` names them, with the records whose changes it has not taken yet; None while the copy of one of them is not finished."""
        if not kg_read.enabled():
            return None
        copied = [r["sk"] for r in await tx.fetch(_KG_COPIED, org, connector_ids, CODE_EPOCH)]
        if len(copied) < len(connector_ids):
            return None
        most = SEED_MAX + 1
        waiting = await tx.fetch(_KG_WAITING, org, connector_ids, most)
        if len(waiting) >= most:
            return None
        rows = await tx.fetch(_KG_SEED, org, copied, list(record_types) if record_types is not None else None, most)
        return sorted({r["id"] for r in (*rows, *waiting)}) if len(rows) < most else None

    # ---- the walk ---------------------------------------------------------------------------------------------------------------------------------------
    async def _record_query_walk(self, tx: Tx, org: str, pushed: Pushdown, cap: int, stop_at: float | None) -> tuple[tuple[WalkEdge, ...], bool]:
        """The walk, level by level from the roots, as edges: at most ``cap`` records and ``WALK_EDGES_PER_NODE`` edges a record, and whether a bound or the time stopped it."""
        spec = pushed["walk"]
        if not spec["link_relations"] and not spec.get("root_children", True):
            return (), False
        roots = list(spec["ids"])
        cap = min(cap, int(spec.get("max_nodes") or cap))
        budget = cap * WALK_EDGES_PER_NODE
        edges: list[WalkEdge] = []
        seen, frontier, capped = set(roots), sorted(set(roots)), False
        for level in range(walk_levels(pushed)):
            capped = capped or level > 0 and bool(frontier) and _over(stop_at)
            if not frontier or capped:
                break
            sql, args = _walk_level(spec, frontier, budget - len(edges) + 1, first=level == 0)
            rows = await _read(tx, sql, org, *args)
            if len(edges) + len(rows) > budget:
                capped, rows = True, rows[:budget - len(edges)]
            edges += [WalkEdge(r["id"], r["parent"], r["connector"] or "") for r in rows]
            frontier = sorted({r["id"] for r in rows} - seen)
            seen.update(frontier)
            capped = capped or len(seen) - len(set(roots)) > cap
        walk, dropped = bounded_walk(roots, edges, cap)
        return walk, capped or dropped

    # ---- the rows ---------------------------------------------------------------------------------------------------------------------------------------
    async def get_record_query_rows(self, org_id: str, *, admitted: AdmittedIds, pushdown: Pushdown, timeout_seconds: float | None = None) -> list[dict[str, Any]]:
        """See :meth:`IGraphDBProvider.get_record_query_rows`."""
        admitted.check_org(org_id)
        org = _bound(org_id) if org_id else current_org_id()
        if not org_id or not admitted.ids:
            return []
        facts = pushdown.get("facts") or {}
        scope = _sql.admitted_records("r", "$2", admitted=admitted)
        p = Params([org, list(dict.fromkeys(scope.params["$2"])), LINKED_PER_ROW])
        # Which classified entities the query names each row links to: the scan also passes rows not classified yet, which the evaluator must tell apart.
        named = [(entity, held) for entity in classified_entities(pushdown) if (held := _has_entity(p, str(entity["type"]), str(entity["id"]))) is not None]
        columns = [f"{_people_of_row(p, facts)} AS people", f"{_organizations_of_row(p, facts)} AS organizations", f"{_links_of_row(p, facts)} AS links",
                   f"{_commenter_edges_of_row(p)} AS commenter_edges", f"{_CHANNEL_OF_ROW} AS channel",
                   f"{_ATTACHED_FILE_OF_ROW} AS attached_file",
                   *(f"{held} AS entity_{i}" for i, (_, held) in enumerate(named))]
        if facts.get("parents"):
            parents = _hierarchy.parent_ids("r", p.add(_j(family_type_sets())), p.add(containment_param()), p.add(sorted(CONTENT_TYPES)), admitted=admitted)
            columns.append(f"{parents} AS parents")
        typed = sql_edges_at("e", "from", "r.id", f"e.coll = 'isOfType' AND e.to_coll IN {_TYPED_COLLECTIONS}", joined=f" CROSS JOIN {sql_node('w', 'e.to_coll', 'e.to_id')}")
        sql = f"""/* pipeshub:graph.get_record_query_rows */ SELECT r.id, r.doc, (SELECT jsonb_object_agg(t.coll, t.doc) FROM (SELECT w.coll, w.doc {typed}) t) AS typed,
              {", ".join(columns)}
            FROM {scope.text} WHERE r.doc->>'orgId' = $1 AND {sql_live_record('r')}"""
        found = await self._q(lambda tx: _read(tx, sql, *p.values), None, timeout_ms=_timeout_ms(timeout_seconds), custom_plan=True, settings=_BY_KEY)
        rows = []
        for r in found:
            row = _row(r["id"], _doc(r["doc"]), _doc(r["typed"]) if r["typed"] else {})
            row |= {key: _items(r[key]) for key in ("people", "organizations", "links")}
            row[COMMENTER_EDGES_ROW_KEY] = int(r["commenter_edges"])
            row["channel"] = _doc(r["channel"]) if r.get("channel") else None
            row["attachedFile"] = bool(r.get("attached_file"))
            row["entities"] = [{"type": e["type"], "id": e["id"]} for i, (e, _) in enumerate(named) if r[f"entity_{i}"]]
            if facts.get("parents"):
                row["parentIds"] = list(r["parents"])
            rows.append(row)
        return rows

    async def count_record_query_rows(
        self, org_id: str, *, admitted: AdmittedIds, pushdown: Pushdown, fields: RowFields, timeout_seconds: float | None = None,
    ) -> list[tuple[dict[str, Any], int]]:
        """See :meth:`IGraphDBProvider.count_record_query_rows`. Two values are one to PostgreSQL when they are equal as json: the same text, the same number."""
        admitted.check_org(org_id)
        org = _bound(org_id) if org_id else current_org_id()
        if not org_id or not admitted.ids:
            return []
        scope = _sql.admitted_records("r", "$2", admitted=admitted)
        p = Params([org, list(dict.fromkeys(scope.params["$2"]))])
        held, joined = _combination(p, pushdown.get("facts") or {}, fields)
        sql = f"""/* pipeshub:graph.count_record_query_rows */ SELECT c.held, count(*) AS n FROM (SELECT {held} AS held
            FROM {scope.text}{joined} WHERE r.doc->>'orgId' = $1 AND {sql_live_record('r')} OFFSET 0) c GROUP BY c.held"""
        found = await self._q(lambda tx: _read(tx, sql, *p.values), None, timeout_ms=_timeout_ms(timeout_seconds), custom_plan=True, settings=_BY_KEY)
        return [(fields.named(_items(r["held"])), int(r["n"])) for r in found]

    # ---- role carriers ----------------------------------------------------------------------------------------------------------------------------------
    @functools.cached_property
    def _role_carrier_owner(self) -> str:
        return uuid.uuid4().hex

    async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict[str, frozenset[str] | None]:
        """See :meth:`IGraphDBProvider.get_role_carriers`."""
        org, version = _bound(org_id), role_carriers_version()
        if not app_ids:
            return {}
        out: dict[str, frozenset[str] | None] = {}
        for r in await self._q(lambda tx: _read(tx, _CARRIERS, org, list(app_ids)), None):
            doc = _doc(r["doc"])
            pairs = {*(doc.get("roleCarriers") or ()), *(k.removeprefix(_CARRIER_PREFIX) for k in doc if k.startswith(_CARRIER_PREFIX))}
            out[r["id"]] = frozenset(pairs) if doc.get("roleCarriersVersion") == version else None
        return out

    async def _claim_role_carriers(self, org: str, app_id: str, version: str) -> Any:  # noqa: ANN401
        """Take the connector's backfill, or renew this process's hold on it; None for a connector with no node."""
        return await self._q(lambda tx: _first(tx, _CLAIM_CARRIERS, org, app_id, self._role_carrier_owner, version, ROLE_CARRIERS_CLAIM_TTL_MS), None, write=True)

    async def backfill_role_carriers(self, org_id: str, app_id: str, *, limit: int = 500) -> bool | None:
        """See :meth:`IGraphDBProvider.backfill_role_carriers`. The claim, the read of the page and the write of what it found are units of their own, so the connector's row is
        never locked while a page is read."""
        org, version, owner = _bound(org_id), role_carriers_version(), self._role_carrier_owner
        size = min(max(1, int(limit)), PAGE)
        claimed = await self._claim_role_carriers(org, app_id, version)
        if claimed is None or claimed["done"]:
            return True
        if not claimed["free"]:
            return None
        if claimed["stored"] == superseded_role_carriers_version() and claimed["after"] is None:
            carried = await self._carry_role_carriers_forward(org, app_id, version)
            if carried is not None:
                return carried

        async def page(tx: Tx) -> tuple[list[str], list[str]]:
            ids = await records_after(tx, org, app_id, claimed["after"] or "", size)
            return ids, [r["pair"] for r in await _read(tx, _PAGE_CARRIERS, org, ids, role_carrier_edge_types())] if ids else []
        ids, pairs = await self._q(page, None, settings=_BY_KEY)
        done = len(ids) < size
        written = await self._q(lambda tx: _first(tx, _ADVANCE_CARRIERS, org, app_id, owner, version, ROLE_CARRIERS_CLAIM_TTL_MS, pairs, done, ids[-1] if ids else None),
                                None, write=True)
        if written is None or not written["mine"]:
            return None
        return done and bool(written["forward"])

    async def _carry_role_carriers_forward(self, org: str, app_id: str, version: str) -> bool | None:
        """A connector exact under the set before ``ROLE_CARRIERS_ADDED_EDGE_TYPES``, made exact for ``version`` by one bounded probe of the added types' edges on its records.
        True when carried; None when the probe did not finish in time (the caller then pages it) or the claim was lost or the stored set changed meanwhile."""
        added = list(ROLE_CARRIERS_ADDED_EDGE_TYPES)
        try:
            # The statement limit stops only what the server still runs; the client's wait, a little longer, covers a server that stops answering.
            probed = await asyncio.wait_for(self._q(lambda tx: _read(tx, _PROBE_CARRIERS, org, app_id, added), None,
                                                    timeout_ms=int(ROLE_CARRIERS_PROBE_TIMEOUT_SECONDS * 1000)), ROLE_CARRIERS_PROBE_CLIENT_TIMEOUT_SECONDS)
        except Exception as exc:  # too large for one statement, or the store failed: the full backfill is always safe
            error_class.log_failure(self.logger, "graph.provider.failed", exc, level=logging.DEBUG, include_error_text=False, op="_carry_role_carriers_forward", app_id=app_id)
            return None
        written = await self._q(lambda tx: _first(tx, _CARRY_CARRIERS, org, app_id, self._role_carrier_owner, version, superseded_role_carriers_version(),
                                                  sorted({r["pair"] for r in probed})), None, write=True)
        return True if written is not None and written["mine"] else None

    async def chat_records_unmarked(self, org_id: str, app_id: str) -> bool:
        """See :meth:`IGraphDBProvider.chat_records_unmarked`. Page by page of the connector's records, each page a read of its own, so no statement reads more
        than one page whatever the connector's size; it stops at the first page that holds one."""
        org, after = _bound(org_id), ""
        while True:
            async def page(tx: Tx, after: str = after) -> tuple[list[str], bool]:
                ids = await records_after(tx, org, app_id, after, PAGE)
                return ids, bool(ids) and bool(await _read(tx, _UNMARKED_CHAT_RECORDS, org, ids, RecordType.MESSAGE.value))
            ids, found = await self._q(page, None, settings=_BY_KEY)
            if found:
                return True
            if len(ids) < PAGE:
                return False
            after = ids[-1]

    async def get_chat_author_stamps(self, org_id: str, app_ids: list[str]) -> dict[str, int | None]:
        """See :meth:`IGraphDBProvider.get_chat_author_stamps`."""
        org = _bound(org_id)
        if not app_ids:
            return {}
        return {r["id"]: _doc(r["doc"]).get(CHAT_AUTHORS_VERSION_FIELD) for r in await self._q(lambda tx: _read(tx, _CHAT_STAMPS, org, list(app_ids)), None)}

    async def backfill_chat_authors(self, org_id: str, app_id: str, *, limit: int = 500) -> bool | None:
        """See :meth:`IGraphDBProvider.backfill_chat_authors`. The claim is a unit of its own; the page is one unit: its records are locked before their
        author edges are read, then the pair is noted, the edges are copied and the cursor moves (the app's row last, as a connector save locks a record before
        it notes a pair on its app). A claim lost meanwhile rolls the page back."""
        org, owner = _bound(org_id), self._role_carrier_owner
        size = min(max(1, int(limit)), PAGE)
        message, authored, involved = RecordType.MESSAGE.value, EntityRelations.AUTHORED_BY.value, EntityRelations.INVOLVED_IN.value
        claimed = await self._q(lambda tx: _first(tx, _CLAIM_CHAT_AUTHORS, org, app_id, owner, [str(v) for v in CHAT_AUTHORS_COPIED_VERSIONS],
                                                     CHAT_AUTHORS_CLAIM_TTL_MS),
                                None, write=True)
        if claimed is None or claimed["done"]:
            return True
        if not claimed["free"]:
            return None

        async def page(tx: Tx) -> int:
            ids = await records_after(tx, org, app_id, claimed["after"] or "", size)
            locked = [r["id"] for r in await _read(tx, _LOCK_CHAT_RECORDS, org, ids, message)] if ids else []
            bare = [r["id"] for r in await _read(tx, _BARE_CHAT_RECORDS, org, locked, message, authored, involved)] if locked else []
            if bare:
                await _note_role_carriers(tx, org, [{"rid": rid, "edge": authored} for rid in bare])
                await _read(tx, _COPY_CHAT_AUTHORS, org, bare, message, authored, involved, EntityOrigin.INFERRED.value)
            done = len(ids) < size
            moved = await _first(tx, _ADVANCE_CHAT_AUTHORS, org, app_id, owner, CHAT_AUTHORS_COPIED_VERSION, CHAT_AUTHORS_CLAIM_TTL_MS, done,
                                 ids[-1] if ids else None)
            if moved is None or not moved["mine"]:
                raise _ClaimLost
            return len(ids)

        try:
            read = await self._q(page, None, write=True, settings=_BY_KEY)   # sql_edges_at keeps its lookups on the index only under these
        except _ClaimLost:
            return None
        return read < size

    async def get_commenter_backfill_stamps(self, org_id: str, app_ids: list[str]) -> dict[str, int | None]:
        """See :meth:`IGraphDBProvider.get_commenter_backfill_stamps`."""
        org = _bound(org_id)
        if not app_ids:
            return {}
        return {r["id"]: _doc(r["doc"]).get(COMMENTERS_BACKFILLED_FIELD) for r in await self._q(lambda tx: _read(tx, _STAMPS, org, list(app_ids)), None)}


def _items(raw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    """A json array column as the row holds it (``_doc`` decodes objects alone)."""
    return _doc('{"items": ' + raw + "}")["items"] if isinstance(raw, str) else list(raw)
