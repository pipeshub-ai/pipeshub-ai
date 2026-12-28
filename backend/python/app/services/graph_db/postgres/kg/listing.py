"""A connector's flat listing from the typed graph: the structure of the listing (which rows, in which order, how many) read from ``kg.records``; who may see a row is decided by the caller.

Structure may lag the graph by the drain lag (a record moved a moment ago may still list in its old folder); access never does, because the caller asks the access check about every row it
keeps (kg classes for a connector kg serves, the live walk otherwise). A row is a candidate when it is live, no placeholder, not another organisation's, and not hidden by a group that hides
its children (the listing honours that navigation flag, the access check does not). The statements read a connector's rows in the order of the listing by the partial indexes of kg_0009, in
windows, from a boundary (keyset), so a page never scans the connector.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.services.graph_db.common.name_match import (
    _REPLACEMENTS,
    file_name_query,
    name_query_key,
)
from app.services.graph_db.common.utils import (
    KH_DATES_RECORDS_ONLY,
    kh_author_edges,
    kh_author_ids,
    kh_modifier_edges,
    kh_modifier_ids,
)

# sort field -> (column, whether it is text compared as bytes: the order of the code points)
SORTS: dict[str, tuple[str, str]] = {"name": ("name_key", "name_sort"), "updatedAt": ("updated_ms", "updated_ms"), "createdAt": ("created_ms", "created_ms"), "sizeInBytes": ("size_bytes", "size_bytes")}
LIVE = "r.kind IN (2, 3) AND NOT r.deleted AND NOT r.placeholder AND NOT r.alien"        # as the partial indexes spell it


def held_elsewhere(a: str, org: str | None = None) -> str:
    """Row ``a``'s id is held by kg in another of apps, groups and records: a seek of ``records_id`` per other collection, the seek ``read.BY_ID`` reads every
    collection by (any row of the id: deleted, placeholder or alien too). ``read.decide`` sends such an id to the walk ("ambiguous"), and a literal so held is not vouched for.
    ``org``: the org as SQL, for a row without its ``org_id`` column (``{a}.org_id`` by default)."""
    return (f"EXISTS (SELECT 1 FROM unnest('{{1,2,3}}'::smallint[]) AS o(coll) CROSS JOIN LATERAL (SELECT k.id FROM kg.records k WHERE k.org_id = {org or f'{a}.org_id'} AND k.coll = o.coll "
            f"AND k.id >= {a}.id ORDER BY k.id LIMIT 1) t WHERE o.coll <> {a}.coll AND t.id = {a}.id)")
# The ids among the rows ``$2`` (sks) that kg holds in another collection too (:func:`held_elsewhere`): the access check answers those by id.
HELD_TWICE = f"/* pipeshub:kg.held_twice */ SELECT r.id FROM kg.records r WHERE r.org_id = $1 AND r.sk = ANY($2::bigint[]) AND {held_elsewhere('r')}"
# The bytes of name_sort the name indexes key on (kg_0009): a name is unbounded and a btree entry is not. Ordering by (prefix, name_sort) is ordering by name_sort.
NAME_PREFIX = 1024
COLS = "r.sk, r.coll, r.id, r.kind, r.folder, r.placeholder, r.hide_children, r.parent_sk, r.group_sk, r.name_key, r.name_sort, r.updated_ms, r.created_ms, r.size_bytes, r.r13, r.path IS NOT NULL AS has_path, r.class_id, r.fence_job IS NOT NULL AS fenced, r.app_sk, r.deleted, r.alien"
ROWS = "kg.records r"

# The copy state of a connector: its node key, the code epoch of its copy and the copy's cursor ('done' once every node is copied).
# One row, with the connector's document (``app_doc``) beside it; ``sk`` is NULL when kg holds no key for the connector.
STATE = """/* pipeshub:kg.listing_state */ SELECT k.sk, s.code_epoch, s.backfill_cursor, n.doc AS app_doc FROM (SELECT $1::text AS org_id, $2::text AS id) q
    LEFT JOIN kg.node_keys k ON k.org_id = q.org_id AND k.coll = 1 AND k.id = q.id LEFT JOIN kg.projection_state s ON s.org_id = k.org_id AND s.app_sk = k.sk
    LEFT JOIN graph.nodes n ON n.org_id = q.org_id AND n.coll = 'apps' AND n.id = q.id"""
# Whether the connector has a record or a record group in the graph, live or deleted (what its copy would hold besides the connector itself). Read only for a connector kg has not
# finished copying: the records by their index on the connector, the groups (no such index) by the org's groups, which are few beside its records.
HOLDS = """/* pipeshub:kg.listing_holds */ SELECT EXISTS (SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND doc->>'connectorId' = $2)
    OR EXISTS (SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'recordGroups' AND doc->>'connectorId' = $2)"""

def hidden_row(a: str, app: str) -> str:
    """The row ``a`` (a ``kg.records`` row) is one a group of the connector ``app`` (an sk) that hides its children hides: such a hider lies above it by the hierarchy (the
    primary parent and the hierarchy links), or a group it belongs to (its group, a membership link) is such a hider or lies below one. The hider itself is listed. Walked up
    from the row itself, each ancestor once (a cycle ends the walk, and there is no depth bound: the rule is the same at any depth), so a statement that asks it carries and
    counts no hidden rows: its cost is the row's ancestors, whatever the connector hides elsewhere. Every read is by a key and of the org ``$1``. The one rule of the listing,
    the browse and the Author options."""
    return (f"EXISTS (WITH RECURSIVE hz_up(sk) AS (SELECT {a}.parent_sk WHERE {a}.parent_sk IS NOT NULL "
            f"UNION SELECT hz_l.parent_sk FROM kg.links hz_l WHERE hz_l.org_id = $1 AND hz_l.child_sk = {a}.sk AND hz_l.kind IN (1, 2) "
            f"UNION SELECT {a}.group_sk WHERE {a}.group_sk IS NOT NULL "
            "UNION SELECT hz_n.p FROM hz_up hz_u CROSS JOIN LATERAL ("
            "SELECT hz_x.parent_sk AS p FROM kg.records hz_x WHERE hz_x.org_id = $1 AND hz_x.sk = hz_u.sk AND hz_x.parent_sk IS NOT NULL "
            "UNION ALL SELECT hz_k.parent_sk FROM kg.links hz_k WHERE hz_k.org_id = $1 AND hz_k.child_sk = hz_u.sk AND hz_k.kind = 1) hz_n) "
            f"SELECT 1 FROM hz_up JOIN kg.records hz_h ON hz_h.org_id = $1 AND hz_h.sk = hz_up.sk AND hz_h.hide_children AND hz_h.app_sk = {app})")


def not_hidden(a: str, hider_app: str) -> str:
    """The row ``a`` is not hidden (:func:`hidden_row`) by a group of the connector the parameter ``hider_app`` names: the listed connector's sk when it has a group that hides
    its children that has a child or a member (``HIDES``), NULL when it has none (nothing is hidden, nothing is walked)."""
    return f"NOT ({hider_app}::bigint IS NOT NULL AND {hidden_row(a, hider_app + '::bigint')})"


# The rows among the sks ``$2`` a group of the connector ``$3`` that hides its children hides (``hidden_row``): a start, the chain-tops a browse places.
HIDDEN_OF = "/* pipeshub:kg.listing_hidden_of */ SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.sk = ANY($2::bigint[]) AND " + hidden_row("r", "$3::bigint")


# The live rows of the connector ``$2`` that no group of it which hides its children hides, as ``sks``; NULL when the rows read for them are ``$3`` or more. Such a row has no such group
# above it, so a walk down from the connector that goes no further than those groups (through any other node, whatever its state) meets it, or no walk from the connector does: its
# stored depth is 0 (``kg.depth``, which must be current: :data:`DEPTH_READY`). The rule itself is asked of each, for what hides a row beside the way it was met. The recursion reads
# only the rows its reader asks for, so a wide connector costs ``$3`` rows.
SHOWN = f"""/* pipeshub:kg.listing_shown */ WITH RECURSIVE down(sk, hides) AS (SELECT $2::bigint, false UNION SELECT c.sk, c.hide_children FROM down d CROSS JOIN LATERAL (
      SELECT k.sk, k.hide_children FROM kg.records k WHERE k.org_id = $1 AND k.parent_sk = d.sk AND k.kind IN (2, 3)
      UNION ALL SELECT k.sk, k.hide_children FROM kg.links l JOIN kg.records k ON k.org_id = $1 AND k.sk = l.child_sk AND k.kind IN (2, 3)
        WHERE l.org_id = $1 AND l.parent_sk = d.sk AND l.kind = 1) c WHERE NOT d.hides),
  met AS MATERIALIZED (SELECT m.sk FROM ((SELECT d.sk FROM down d LIMIT $3) UNION ALL (SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.app_sk = $2 AND {LIVE} AND r.hdepth = 0 LIMIT $3)) m LIMIT $3)
  SELECT CASE WHEN n.n < $3 THEN ARRAY(SELECT r.sk FROM met CROSS JOIN LATERAL (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.sk = met.sk LIMIT 1) r
    WHERE r.app_sk = $2 AND {LIVE} AND NOT {hidden_row('r', '$2::bigint')}) END AS sks FROM (SELECT count(*) AS n FROM met) n"""


# The live records of the connector ``$2`` with an Author-facet edge (types ``$4``) to one of the ids ``$3``, a user or a person node of the org, that are no folder,
# placeholder or internal record and that no group of the connector hiding its children hides (``$5``: the connector when it has one, ``not_hidden``): read from the edges by their target (``edges_by_target``), so the cost is the
# authors' edges, not the connector's rows. The listing admits these before it pages (``KhListingMixin._kh_author_scope``).
AUTHOR_ROWS = """/* pipeshub:kg.listing_author_rows */ SELECT DISTINCT r.sk, r.id FROM graph.edges e
    JOIN kg.records r ON r.org_id = e.org_id AND r.app_sk = $2 AND r.id = e.from_id
    WHERE e.org_id = $1 AND e.coll = 'entityRelations' AND e.to_id = ANY($3::text[]) AND e.from_coll = 'records' AND e.to_coll IN ('users', 'person')
      AND e.ekey = ANY($4::text[]) AND r.kind = 3 AND NOT r.folder AND NOT r.placeholder AND """ + LIVE + """ AND """ + not_hidden("r", "$5") + """
      AND EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = e.org_id AND n.coll = e.to_coll AND n.id = e.to_id)
      AND NOT EXISTS (SELECT 1 FROM graph.nodes d WHERE d.org_id = r.org_id AND d.coll = 'records' AND d.id = r.id AND d.doc->'isInternal' = 'true'::jsonb)"""
# The same read for a listing that sends both people facets: ``$6`` / ``$7`` are the second facet's ids and edge types, and a row must have an edge of each, so the database
# intersects them and only the intersection comes back (a facet wider than the scope bound alone is no refusal; the bound is on what the facets keep together).
AUTHOR_ROWS_AND = AUTHOR_ROWS.replace("kg.listing_author_rows", "kg.listing_author_rows_and") + """
      AND EXISTS (SELECT 1 FROM graph.edges e2 WHERE e2.org_id = r.org_id AND e2.coll = 'entityRelations' AND e2.from_id = r.id AND e2.from_coll = 'records'
        AND e2.to_id = ANY($6::text[]) AND e2.to_coll IN ('users', 'person') AND e2.ekey = ANY($7::text[])
        AND EXISTS (SELECT 1 FROM graph.nodes n2 WHERE n2.org_id = e2.org_id AND n2.coll = e2.to_coll AND n2.id = e2.to_id))"""
HAS_HIDER = "/* pipeshub:kg.listing_hiders */ SELECT EXISTS (SELECT 1 FROM kg.records WHERE org_id = $1 AND app_sk = $2 AND hide_children)"
# Whether a group of the connector ``$2`` that hides its children hides anything: it has a child (the primary parent, a link) or a member (its group, a link). With none,
# nothing is hidden (the rows a hider hides are below it or members of it or of a row below it) and the statements walk no row's ancestors. Its hiders by their own index,
# each probed by a key: an existence, never a count, so what it reads is the same however much is hidden, and it decides how a statement reads, never what it answers.
HIDES = """/* pipeshub:kg.listing_hides */ SELECT EXISTS (SELECT 1 FROM kg.records h WHERE h.org_id = $1 AND h.app_sk = $2 AND h.hide_children AND (
    EXISTS (SELECT 1 FROM kg.records c WHERE c.org_id = $1 AND c.parent_sk = h.sk) OR EXISTS (SELECT 1 FROM kg.records m WHERE m.org_id = $1 AND m.group_sk = h.sk)
    OR EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk = h.sk)))"""


class Fallback(Exception):
    """The listing cannot be answered as asked (a sort or filter kg has no column for)."""


@dataclass
class Params:
    values: list[Any] = field(default_factory=list)

    def add(self, value: Any) -> str:  # noqa: ANN401
        self.values.append(value)
        return f"${len(self.values)}"


SET_MIN = 32        # an array parameter longer than this is tested as a set by :func:`as_sets`
_ARRAY_TEST = re.compile(r"(=\s*ANY|<>\s*ALL)\(\$(\d+)(::[a-z_ ]+\[\])\)")


def as_sets(sql: str, values: list[Any] | tuple[Any, ...]) -> str:
    """``sql`` with each ``= ANY($k::T[])`` and ``<> ALL($k::T[])`` whose array has more than :data:`SET_MIN` elements written as ``IN (SELECT unnest($k::T[]))`` and
    ``NOT IN (...)``: the same three-valued test. As a constant array the planner estimated every element in every place it is tested (``listing_arrows`` and ``browse_count``
    planned in 21-50 and 6-24 ms with 24k classes); as a subquery it does not (under 1 ms), and the executor tests each row against a hash of the set built once per statement
    (a hashed SubPlan), as it does a constant array. Read through a one-row subquery instead, the array lost that hash and a wide node's count took 1.6 s for 20k children."""
    big = {i + 1 for i, v in enumerate(values) if isinstance(v, (list, tuple)) and len(v) > SET_MIN}

    def test(m: re.Match[str]) -> str:
        return f"{'' if m[1].startswith('=') else 'NOT '}IN (SELECT unnest(${m[2]}{m[3]}))" if int(m[2]) in big else m[0]
    return _ARRAY_TEST.sub(test, sql) if big else sql


def name_prefix(alias: str = "r") -> str:
    """The indexed prefix of a row's name key, spelt as the indexes of kg_0009 spell it (the planner matches the expression)."""
    return f"substring({alias}.name_sort FROM 1 FOR {NAME_PREFIX})"


def order(field_: str, sort_dir: str, direction: str, alias: str = "r") -> str:
    """The listing's order as SQL: rows without a key after the rows with one, the key in the sort direction, the id ascending; all three flipped for a previous page."""
    _, col = SORTS[field_]
    rev = direction == "prev"
    keys = [name_prefix(alias), f"{alias}.{col}"] if field_ == "name" else [f"{alias}.{col}"]
    way = f'{"DESC" if (sort_dir == "DESC") != rev else "ASC"} NULLS {"FIRST" if rev else "LAST"}'
    return ", ".join(f"{k} {way}" for k in keys) + f', {alias}.id COLLATE "C" {"DESC" if rev else "ASC"}'


def after(field_: str, sort_dir: str, direction: str, boundary: dict[str, Any], p: Params) -> list[str]:
    """The rows past a boundary (the last row of the page before, or the last row looked at), as disjoint conditions: one statement reads each by a range of the sort index."""
    value_col, col = SORTS[field_]
    text = field_ == "name"
    fwd, asc = direction == "next", sort_dir == "ASC"
    rank, bid = int(boundary["nullRank"]), str(boundary["id"])
    key = f"r.{col}"
    lead = name_prefix() if text else key      # the leading key of the sort index (NULL exactly when the key is), so a test of NULL is a range of it
    idp = p.add(bid)
    id_past = f'r.id COLLATE "C" {">" if fwd else "<"} {idp}::text COLLATE "C"'
    if rank == 1:
        return [f"{lead} IS NULL AND {id_past}"] if fwd else [f"{lead} IS NOT NULL", f"{lead} IS NULL AND {id_past}"]
    bk = boundary.get("sortKey")
    if bk is None or isinstance(bk, bool) or (not text and not isinstance(bk, int)) or (text and not isinstance(bk, str)):
        raise Fallback("cursor")
    past = ">" if asc == fwd else "<"
    if text:      # by the indexed prefix first: a key past the boundary's prefix is past the boundary, and only a key with the boundary's prefix needs the whole value
        raw = bk.encode("utf-16-be", "surrogatepass")
        bkp, pre = f"{p.add(raw)}::bytea", f"{p.add(raw[:NAME_PREFIX])}::bytea"
        branches = [f"{name_prefix()} = {pre} AND {key} = {bkp} AND {id_past}", f"{name_prefix()} = {pre} AND {key} {past} {bkp}", f"{name_prefix()} {past} {pre}"]
    else:
        bkp = f"{p.add(bk)}::bigint"
        branches = [f"{key} = {bkp} AND {id_past}", f"{key} {past} {bkp}"]
    if fwd:
        branches.append(f"{lead} IS NULL")
    if text:
        # One read in the order of the name index. A reader's row-level security keeps a condition on substring() (not leakproof) out of the index conditions, so each
        # branch read alone was a scan of the organisation's rows (the planner's pick for the equal-prefix ones) or of the connector's.
        # shortcut: the read walks the connector's name index from its start to the boundary (rows before it, not a seek); upgrade to a stored, indexed prefix column
        # if pages deep into a large connector by name must be fast.
        return [f"({') OR ('.join(branches)})"]
    return branches


# A browse's sidebar: the groups, the folders and the records with a live hierarchy child, each looked up by the row's own key (the children index, the key of kg.links; OFFSET 0 keeps
# the planner from joining the test against the organisation's rows). Of those records the browse keeps the ones whose arrow is on (``_kh_browse``): a child is no promise the viewer may open it.
_HAS_CHILD = ("EXISTS (SELECT 1 FROM kg.records k WHERE k.org_id = r.org_id AND k.parent_sk = r.sk AND k.kind IN (2, 3) AND NOT k.deleted AND NOT k.alien OFFSET 0) "
              "OR EXISTS (SELECT 1 FROM kg.links k WHERE k.org_id = r.org_id AND k.parent_sk = r.sk AND k.kind = 1 OFFSET 0)")
WITH_CHILDREN = f"(r.kind = 2 OR r.folder OR {_HAS_CHILD})"
# The same where the stamps are current (a connector kg serves): a record stamped a leaf has no child of any kind (``kg.stamp``: written in the unit that gives a record its first child or
# takes its last), so only the others are looked up: of a folder of 40,000 files, the few that hold something.
WITH_CHILDREN_STAMPED = f"(r.kind = 2 OR r.folder OR (r.leaf IS NOT TRUE AND ({_HAS_CHILD})))"


# The graph nodes of the connector ``$1`` a name search can match (``graph.records_by_name``, graph_0022: a trigram index of the nodes' names): ``$2`` a pattern
# of :func:`name_pattern`, ``$3`` nodes at most.
NAME_NODES = "/* pipeshub:kg.listing_name_nodes */ SELECT coll, node_id FROM graph.records_by_name($1, $2, $3)"
# A word many of the connector's rows hold, told before the trigram read: that read builds the whole bitmap of its pattern (about 3 million entries for one common trigram of a
# 10M org, 330 ms) whatever its limit, only to pass it. ``$3`` rows of the connector spread evenly over its keys (one seek of records_app each: the first rows by key are its
# oldest, often its folders): how many of them the search keeps by its own condition (``filters_sql``). Each row counts once: probes that fall in a gap of the keys (keys are
# shared by every node of the org) all land on the row after it.
# The positions are computed first (OFFSET 0): arithmetic is not leakproof, so compared with the key directly it is no index condition under row security, and every probe
# read the org's rows from the first one.
_SPREAD = ("(SELECT b.lo + (b.hi - b.lo) * g.i / $3 AS at FROM (SELECT min(sk) AS lo, max(sk) AS hi FROM kg.records WHERE org_id = $1 AND app_sk = $2) b "
           "CROSS JOIN generate_series(0, $3 - 1) AS g(i) OFFSET 0) q "
           "CROSS JOIN LATERAL (SELECT r.sk, r.id, r.name_key, r.kind, r.deleted, r.placeholder, r.alien FROM kg.records r WHERE r.org_id = $1 AND r.app_sk = $2 AND r.sk >= q.at "
           "ORDER BY r.sk LIMIT 1) r")


def name_sample_sql(query: str, p: Params) -> str:
    return (f"/* pipeshub:kg.listing_name_sample */ SELECT count(DISTINCT r.sk) FILTER (WHERE {LIVE}{filters_sql({'search_query': query}, p)}) AS hits "
            f"FROM {_SPREAD}")


def matches_sql(where: str, most: str) -> str:
    """How many of the connector ``$2``'s live rows ``where`` keeps, by type, up to ``$3``, and their keys (``sks``) when they are at most ``most`` (a parameter): read under :data:`STORED_PROFILE`, in the
    order the table holds them. A name no index finds is looked for in every row, and in the order of an index nearly each row is another page of the table: 37 seconds from the disk for a word
    that 1.6 million rows do not hold, against 3."""
    return ("/* pipeshub:kg.listing_matches */ WITH m AS MATERIALIZED (SELECT r.sk, r.kind, r.folder FROM kg.records r WHERE r.org_id = $1 AND r.app_sk = $2 "
            f"AND {LIVE}{where} LIMIT $3) SELECT m.kind, m.folder, count(*) AS n, CASE WHEN (SELECT count(*) FROM m) <= {most}::int THEN array_agg(m.sk) END AS sks FROM m GROUP BY m.kind, m.folder")


# The keys ('code:id') of the connector's nodes whose changes the projection has not taken yet (the capture logs a node under its connector, and under the
# one it left), ``$3`` at most: their kg rows may still hold the names the graph no longer has, which the listing's search reads.
NAME_PENDING = ("/* pipeshub:kg.listing_name_pending */ SELECT e AS key FROM kg.graph_changes c CROSS JOIN LATERAL unnest(c.ends) AS e "
                "WHERE c.org_id = $1 AND c.app_id = $2 LIMIT $3")
# Their rows in kg (``$2`` the kg codes of their collections, ``$3`` their ids), each a probe of its key (as :func:`keyed_rows`): as one join with the function the plan
# hashed the organisation's rows.
NAME_ROWS = ("/* pipeshub:kg.listing_name_rows */ SELECT r.sk FROM unnest($2::smallint[], $3::text[]) AS g(coll, id) "
             "CROSS JOIN LATERAL (SELECT * FROM (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.coll = g.coll AND k.id >= g.id ORDER BY k.id LIMIT 1) s WHERE s.id = g.id OFFSET 0) r")
# Whether the database's own lower(), by which ILIKE compares, reads the capitals of i and k as Python's does (which writes name_key): I, the I with a dot and the Kelvin sign. Not in the C
# locale, which knows no letter but ASCII's, nor in a Turkish one, whose I is no capital of i.
NAME_FOLDS = "/* pipeshub:kg.listing_name_folds */ SELECT lower('I') = 'i' AND lower('\u0130') LIKE 'i%' AND lower('\u212a') = 'k'"
# The characters a pattern is made of: those that only themselves and their ASCII capital lowercase to, in Python and in any PostgreSQL locale; and i and k where the database reads their
# capitals alike (NAME_FOLDS). Without them "ticket", "file" or "risk" leave no three characters in a row, and the index has nothing to look up.
_PIECE = re.compile("[0-9a-hjl-z]+")
_PIECE_FOLDED = re.compile("[0-9a-z]+")


def name_pattern(query: str | None, *, folds: bool = False) -> str | None:
    """The ILIKE pattern of ``graph.records_by_name`` for a name search: the query's key (as ``filters_sql`` compares it) cut to its runs of :data:`_PIECE` characters (:data:`_PIECE_FOLDED` where the
    database ``folds``), in order. Every name whose key holds the query's key holds those runs in that order, whatever its case, so the pattern finds every row the search keeps
    (and some it does not; the search's own condition decides). None when no run has three characters: the index has no trigram to look up."""
    if not query:
        return None
    pieces = (_PIECE_FOLDED if folds else _PIECE).findall(name_query_key(query))
    pattern = "%" + "%".join(pieces) + "%"
    return pattern if any(len(p) >= 3 for p in pieces) and len(pattern) <= 2000 else None


STATUS_KEPT = "status_kept"      # among the filters: graph.record_status holds the indexing status of every record of the organisation (graph_0053), which the documents are asked for otherwise


def in_states(p: Params, states: tuple[str, list[str]] | None, rows: str, cols: str) -> str:
    """The FROM item ``rows`` (rows ``r``) cut to the records in one of the indexing ``states`` (the connector's id and the states), ``cols`` of each; ``rows`` itself for None. For a statement that reads all of
    its rows anyway: the records of a state are one range of an index, read once and met by hash, where each row asked by its key (:func:`filters_sql`) is a page of the disk. A full join, since no plan can
    loop over one: a loop, which statistics older than the connector's records make look cheap, would read that range again for every row."""
    if states is None:
        return rows
    app_id, asked = states
    return (f"(SELECT r.* FROM (SELECT {cols}, s.id AS state_of FROM {rows} FULL JOIN (SELECT s.id FROM graph.record_status s WHERE s.org_id = $1 AND s.connector_id = {p.add(app_id)} "
            f"AND s.status = ANY({p.add(list(asked))}::text[])) s ON s.id = r.id OFFSET 0) r WHERE r.kind = 3 AND r.state_of IS NOT NULL) r")


def filters_sql(filters: dict[str, Any], p: Params, *, browse: bool = False, stamped: bool = False) -> str:
    """The content filters of a listing as conditions on a row ``r``. ``connector_ids`` and ``origins`` are the connector's, decided by the caller. ``browse``: a browse's, whose
    sidebar (``only_containers``) also reads the records that have a hierarchy child, for the browse to keep those whose arrow is on (``_kh_browse``); ``stamped``: of a connector kg serves.
    ``$1`` is the organisation in every statement these go into. The probes of graph.nodes and graph.edges name it, not ``r.org_id``: from a constant the planner reads
    one hash partition, else it plans all 16 for each probe (about 30 ms, against 2, to plan a statement that runs in 1 ms)."""
    out: list[str] = []
    if q := filters.get("search_query"):
        name = "r.name_key"
        key = name_query_key(q)
        if " " in key or "σ" in key:       # the listing reads the separators of the name as spaces too, as it does of the query
            for old, new in _REPLACEMENTS:
                name = f"replace({name}, '{old}', '{new}')"
        named = f"strpos({name}, {p.add(key)}) > 0"
        if file := file_name_query(q):      # a file's ending is on its node, not in its name: probed by key, for the rows of exactly that name only
            named = (f"({named} OR (r.name_key = {p.add(file[0])} AND EXISTS (SELECT 1 FROM graph.nodes f WHERE f.org_id = $1 AND f.coll = 'files' AND f.id = r.id "
                     f"AND starts_with(replace(lower(f.doc->>'extension'), '.', ''), {p.add(file[1])}) OFFSET 0)))")
        out.append(named)
    if nt := filters.get("node_types"):
        n = p.add(list(nt))
        out.append(f"((r.kind = 2 AND 'recordGroup' = ANY({n}::text[])) OR (r.kind = 3 AND r.folder AND 'folder' = ANY({n}::text[])) OR (r.kind = 3 AND NOT r.folder AND 'record' = ANY({n}::text[])))")
    if rt := filters.get("record_types"):
        out.append(f"(r.kind = 3 AND r.record_type = ANY({p.add(list(rt))}::text[]))")
    if st := filters.get("indexing_status"):
        # OFFSET 0: a probe of each row's node by its key, in the window's order; as a join the plan read every node of the organisation to keep one window
        held = ("graph.record_status n WHERE n.org_id = $1 AND n.id = r.id AND n.status" if filters.get(STATUS_KEPT) else
                "graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = r.id AND n.doc->>'indexingStatus'")
        out.append(f"(r.kind = 3 AND EXISTS (SELECT 1 FROM {held} = ANY({p.add(list(st))}::text[]) OFFSET 0))")
    for label, col in (("created_at", "created_ms"), ("updated_at", "updated_ms")):
        w = filters.get(label) or {}
        bounds = []
        if w.get("gte") is not None:
            bounds.append(f"r.{col} >= {p.add(int(w['gte']))}::bigint")
        if w.get("lte") is not None:
            bounds.append(f"r.{col} <= {p.add(int(w['lte']))}::bigint")
        if bounds and w.get(KH_DATES_RECORDS_ONLY):       # a group or a folder is listed whatever its own dates
            # joined as at the end of this function: a bare " AND " string reads as a statement fragment to the copied-columns scan
            held = bounds[0] + "".join(f" AND {b}" for b in bounds[1:])
            out.append(f"(r.kind <> 3 OR r.folder OR ({held}))")
        else:
            out.extend(bounds)
    sz = filters.get("size") or {}
    if sz.get("gte") is not None or sz.get("lte") is not None:      # a record with no recorded size is out of a size window: unknown is not empty
        out.append("r.kind = 3")
        if sz.get("gte") is not None:
            out.append(f"r.size_bytes >= {p.add(int(sz['gte']))}::bigint")
        if sz.get("lte") is not None:
            out.append(f"r.size_bytes <= {p.add(int(sz['lte']))}::bigint")
    # Each people facet sent (Author, Last modified by) is one condition of its own, so a record must match every one.
    for people_ids, people_edges in ((kh_author_ids(filters), kh_author_edges), (kh_modifier_ids(filters), kh_modifier_edges)):
        if not people_ids:
            continue
        # A record, not a placeholder or an internal record (the rule of every Author read), with an Author-facet edge to one of the ids, a user or a person
        # node of the row's org: each probe reads the edges' primary key (org, coll, from_id, ...) and the node's, per row, in the window's order (OFFSET 0
        # keeps it a probe). A flat listing reads its rows from ``AUTHOR_ROWS`` admitted first; this keeps every other read (browse, count) to the same rows.
        out.append("(r.kind = 3 AND NOT r.folder AND NOT r.placeholder "
                   "AND NOT EXISTS (SELECT 1 FROM graph.nodes d WHERE d.org_id = $1 AND d.coll = 'records' AND d.id = r.id AND d.doc->'isInternal' = 'true'::jsonb OFFSET 0) "
                   "AND EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'entityRelations' "
                   f"AND e.from_id = r.id AND e.from_coll = 'records' AND e.to_id = ANY({p.add(people_ids)}::text[]) AND e.to_coll IN ('users', 'person') "
                   f"AND e.ekey = ANY({p.add(people_edges())}::text[]) "
                   "AND EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = e.to_coll AND n.id = e.to_id) OFFSET 0))")
    if filters.get("only_containers"):      # a flat listing gives a record no arrow, so its sidebar is the groups and the folders
        out.append((WITH_CHILDREN_STAMPED if stamped else WITH_CHILDREN) if browse else "(r.kind = 2 OR r.folder)")
    return "".join(f" AND {c}" for c in out)


_TYPES = {"recordGroup": (2, False), "folder": (3, True), "record": (3, False)}      # a node type as the row's (kind, folder)
_RANGES = (("created_at", "created_ms", "createdAt"), ("updated_at", "updated_ms", "updatedAt"), ("size", "size_bytes", "sizeInBytes"))


NARROWED = ("node_types", "record_types", "only_containers", *(label for label, _, _ in _RANGES))      # the filters on a column of the row: of its type, its dates, its size


def ranged(filters: dict[str, Any], sort_field: str) -> str | None:
    """The date or size filter that is a range of the listing's order."""
    return next((label for label, _, own in _RANGES if own == sort_field and not (filters.get(label) or {}).get(KH_DATES_RECORDS_ONLY)), None)


def probe_sql(field_: str, sort_dir: str, direction: str, branches: list[str] | None, mark: str) -> str:
    """How many of the next ``$3`` live rows of the connector in the listing's order there are (``n``), and how many of them ``mark`` keeps (``hits``)."""
    return "/* pipeshub:kg.listing_probe */ SELECT count(*) AS n, count(*) FILTER (WHERE w.hit) AS hits FROM (" + page_sql(field_, sort_dir, direction, "", branches, mark=mark) + ") w"


def narrow_sqls(filters: dict[str, Any], sort_field: str) -> list[tuple[str, list[Any]]]:
    """For each filter that an index of the connector ``$2`` answers alone (the types: records_types, kg_0042; a date or a size: the index of that order), the statement of the live rows it leaves
    (``sks``) and its parameters past ``$3``. ``sks`` is NULL when they are ``$3`` or more, which the index alone tells: a filter that leaves many reads no row of the table. The page's
    other conditions are not in it. A date or a size the listing is sorted by is left out: its windows are a range of that order already."""
    out: list[tuple[str, list[Any]]] = []

    def add(source: str, cond: str, args: list[Any]) -> None:
        def rows(what: str) -> str:
            return f"{source.format(what=what)}SELECT {what} FROM kg.records r WHERE r.org_id = $1 AND r.app_sk = $2 AND {LIVE}{cond} LIMIT $3{')' if source else ''}{' r' if source else ''}"
        out.append((f"/* pipeshub:kg.listing_narrow */ SELECT CASE WHEN c.n < $3 THEN ARRAY({rows('r.sk')}) END AS sks FROM (SELECT count(*) AS n FROM ({rows('1')}) t) c", args))
    types = filters.get("node_types") or (list(_TYPES) if filters.get("record_types") or filters.get("only_containers") else [])
    if types:
        pairs = [_TYPES[t] for t in dict.fromkeys(types) if t in _TYPES and not (t == "recordGroup" and filters.get("record_types")) and not (t == "record" and filters.get("only_containers"))]
        args: list[Any] = [[k for k, _ in pairs], [f for _, f in pairs]]
        cond = " AND r.kind = t.kind AND r.folder = t.folder"
        if filters.get("record_types"):
            cond += " AND r.record_type = ANY($6::text[])"
            args.append(list(filters["record_types"]))
        add("SELECT {what} FROM unnest($4::smallint[], $5::boolean[]) AS t(kind, folder) CROSS JOIN LATERAL (", cond, args)
    for label, col, _ in _RANGES:
        w = filters.get(label) or {}
        bounds = [(op, w[k]) for k, op in (("gte", ">="), ("lte", "<=")) if w.get(k) is not None]
        if bounds and label != ranged(filters, sort_field) and not w.get(KH_DATES_RECORDS_ONLY):
            add("", "".join(f" AND r.{col} {op} ${i}::bigint" for i, (op, _) in enumerate(bounds, 4)), [int(v) for _, v in bounds])
    return out


# A window of a page (``page_sql``), and a node's children read up to a bound in no order (held, sampled, undecided, counted), are read with sorts, sequential and bitmap
# scans off, so the index of the order (or of the parent) is the only plan that answers them. With analysed statistics a new organisation's node or connector is estimated at
# a row or two, or its folder at many rows of a table its rows were appended to: a window's LIMIT then saved nothing, and the planner read every row by the narrowest index
# and sorted them all, or a bounded read scanned the table from its start until it had found enough of the node's rows. A sort that remains (the window's own, under the
# admitted page's outer order) costs ``disable_cost`` on PostgreSQL 17, so JIT is off too, or it would compile it. The statement returns the settings as they were, for
# ``PAGE_RESTORE`` (the page's other reads share its snapshot's transaction).
PAGE_PROFILE = ("/* pipeshub:kg.page_profile */ WITH s AS MATERIALIZED (SELECT current_setting('enable_sort') AS o, current_setting('enable_seqscan') AS q, "
                "current_setting('enable_bitmapscan') AS b, current_setting('jit') AS j) SELECT o, q, b, j, set_config('enable_sort', 'off', true), "
                "set_config('enable_seqscan', 'off', true), set_config('enable_bitmapscan', 'off', true), set_config('jit', 'off', true) FROM s")
PAGE_RESTORE = ("/* pipeshub:kg.page_restore */ SELECT set_config('enable_sort', $1, true), set_config('enable_seqscan', $2, true), set_config('enable_bitmapscan', $3, true), "
                "set_config('jit', $4, true)")
# A read of a whole connector (``matches_sql``) in the order the table holds its rows: with the index scans off, the pages of its rows are first collected from an index and then read once each,
# ahead of the need. Returned and set back as :data:`PAGE_PROFILE`.
STORED_PROFILE = ("/* pipeshub:kg.stored_profile */ WITH s AS MATERIALIZED (SELECT current_setting('enable_indexscan') AS i, current_setting('enable_seqscan') AS q, "
                  "current_setting('jit') AS j) SELECT i, q, j, set_config('enable_indexscan', 'off', true), set_config('enable_seqscan', 'off', true), set_config('jit', 'off', true) FROM s")
STORED_RESTORE = ("/* pipeshub:kg.stored_restore */ SELECT set_config('enable_indexscan', $1, true), set_config('enable_seqscan', $2, true), set_config('jit', $3, true)")


_OTHER_SORT_KEYS = {"name_key", "name_sort", "size_bytes"}      # columns of COLS only a sort reads


def page_cols(field_: str) -> str:
    """:data:`COLS` less the sort keys of the other sorts (a window reads up to WINDOW_MAX rows a connector, each decoded on the event loop; the name keys are its widest
    columns). The page's rows read their own sort's keys (the order, the cursor) and the dates (the row's ``createdAt`` and ``updatedAt``), never another sort's."""
    keep = set(SORTS[field_])
    return ", ".join(c for c in COLS.split(", ") if c[2:] in keep or c[2:] not in _OTHER_SORT_KEYS)


def page_sql(field_: str, sort_dir: str, direction: str, where: str, branches: list[str] | None, admit: str | None = None, scopes: list[tuple[str, ...]] | None = None,
             *, mark: str | None = None, held_twice: bool = False) -> str:
    """The window of the sort order past the boundary, ``$3`` rows; ``where`` is the connector's conditions and the filters (``$1`` the org, ``$2`` the connector). ``admit``, when given, is a condition
    on the rows of the window (alias ``w``: what the viewer's classes open), answered as the column ``ok``: only the rows it opens (within ``mark``, if given) and the window's
    last row are returned, in the window's order, each with ``window_rows``, the rows the window read (:func:`window_size`). ``scopes`` replaces the connector's live
    rows with other row sets (each the rows and a condition on ``r``, read in its own range: :func:`browse_scopes`): a browse's children. ``mark``, when given, is a condition on
    ``r`` answered as the column ``hit`` of every row read, not a condition of the read (``kgl.within_sql``). A scope with a third element answers that as its ``hit`` itself
    (:func:`depth_scopes`); the other scopes' rows are then marked once the window is merged, so the mark may read only the window's columns (as ``within_sql`` does).
    ``held_twice`` answers ``ambiguous``, :func:`held_elsewhere` of each row of the window."""
    o = order(field_, sort_dir, direction)
    base = [(ROWS, f"r.app_sk = $2 AND {LIVE}")] if scopes is None else scopes
    cols = page_cols(field_)
    # The mark and the seeks of held_twice are asked of the merged window's rows, not in each read: a read is planned with every subquery it carries (a depth bound's
    # mark, planned in each of its 12 reads, took 30 ms a window), and runs it on every row it hands to the merge (up to its ranges times the window's rows).
    late = mark is not None and any(len(sc) > 2 for sc in base)

    def hit(own: list[str]) -> str:
        return "" if mark is None else f", {own[0] if own else 'NULL::boolean' if late else f'({mark})'} AS hit"
    reads = [f"(SELECT {cols}{hit(own)} FROM {rows} WHERE r.org_id = $1 AND {sc}{where}{f' AND ({b})' if b else ''} ORDER BY {o} LIMIT $3)"
             for rows, sc, *own in base for b in (branches or [None])]
    if len(reads) == 1 and admit is None and not (late or held_twice):
        return "/* pipeshub:kg.listing_page */ " + reads[0][1:-1]
    inner = reads[0] if len(reads) == 1 else f"SELECT * FROM ({' UNION ALL '.join(reads)}) r ORDER BY {o} LIMIT $3"
    if late or held_twice:
        names = ", ".join(f"r.{c.rsplit(' AS ', 1)[-1].removeprefix('r.')}" for c in cols.split(", "))
        marks = f", coalesce(r.hit, {mark}) AS hit" if late else ", r.hit" if mark is not None else ""
        if held_twice:      # ``ambiguous``: :func:`held_elsewhere` of each row
            marks += f", {held_elsewhere('r', '$1')} AS ambiguous"
        inner = f"SELECT {names}{marks} FROM ({inner}) r ORDER BY {o}"
    if admit is None:
        return f"/* pipeshub:kg.listing_page */ {inner}"
    return "/* pipeshub:kg.listing_page_admitted */ " + _admitted(inner, order(field_, sort_dir, direction, "w"), admit, marked=mark is not None)


def _admitted(inner: str, by: str, admit: str, *, marked: bool) -> str:
    """The window ``inner`` (alias ``w``, in the order ``by``) cut to the rows ``admit`` opens, as :func:`page_sql` describes."""
    # Only the rows the classes open (and within the mark) are returned, with the window's last row (its boundary) and, on every row, how many rows the window read
    # (``window_rows``): the caller decodes each row on the event loop, and most of a window is rows the viewer may not see.
    keep = "w.ok AND w.hit" if marked else "w.ok"
    # Not written through as_sets: read as parameters the window's class arrays measured slower (8 to 65 ms a window, through a one-row subquery); the set form is not measured here.
    return (f"SELECT w.* FROM (SELECT w.*, ({admit}) AS ok, count(*) OVER () AS window_rows, row_number() OVER (ORDER BY {by}) AS window_at "
            f"FROM ({inner}) w) w WHERE {keep} OR w.window_at = w.window_rows ORDER BY {by}")


def _status_rows(p: Params, app_id: str, states: str, boundary: dict[str, Any] | None, direction: str = "next") -> str:
    """The next ``$3`` of the connector's records in one of the indexing states of the parameter ``states``, last changed first (backwards for a previous page), past ``boundary``: ``id`` and ``updated_ms``."""
    app, o = p.add(app_id), order(*PATH_SORT, direction)
    reads = " UNION ALL ".join(
        f"(SELECT r.id, r.updated_ms FROM graph.record_status r WHERE r.org_id = $1 AND r.connector_id = {app} AND r.status = t.state AND {b} ORDER BY {o}{_limit('$3')})"
        for b in (after(*PATH_SORT, direction, boundary, p) if boundary is not None else ["true"]))
    return f"(SELECT r.id, r.updated_ms FROM (SELECT DISTINCT unnest({states}::text[]) AS state) t CROSS JOIN LATERAL ({reads}) r ORDER BY {o}{_limit('$3')})"


# The ids of the records of the connector ``$2`` in one of the indexing states ``$3``, live or not, ``$4`` at most: in the order of record_status_listed, which only that index has.
STATUS_IDS = """/* pipeshub:kg.listing_status_ids */ SELECT s.id FROM (SELECT DISTINCT unnest($3::text[]) AS state) t CROSS JOIN LATERAL (SELECT r.id FROM graph.record_status r
    WHERE r.org_id = $1 AND r.connector_id = $2 AND r.status = t.state ORDER BY r.updated_ms DESC NULLS LAST, r.id COLLATE "C" LIMIT $4) s LIMIT $4"""


def status_page_sql(p: Params, app_id: str, states: str, boundary: dict[str, Any] | None, mark: str, admit: str | None = None, *, direction: str = "next", held_twice: bool = False) -> str:
    """:func:`page_sql` of the updatedAt order, descending, over the connector's records in one of the indexing states of the parameter ``states`` alone: the window is ``$3`` rows of ``graph.record_status`` (by
    its index of the status in that order, graph_0053), each beside its kg row, and ``mark`` (what else the row must be, a live row of the connector first of all) is answered as ``hit``. kg keeps
    no status: the indexing pipeline changes it several times a record and the projection does not follow. As a condition, each row of the sort order was looked up in the graph until
    the window was full: for a status few records have, the whole connector (a minute at a million). A record kg has no row of is a row of the window with no key, never a hit."""
    cols = ", ".join(c for c in page_cols("updatedAt").split(", ") if c not in ("r.id", "r.updated_ms"))
    twice = f", {held_elsewhere('r', '$1')} AS ambiguous" if held_twice else ""
    inner = (f"SELECT s.id, s.updated_ms, {cols}, coalesce({mark}, false) AS hit{twice} FROM {_status_rows(p, app_id, states, boundary, direction)} s "
             "LEFT JOIN LATERAL (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.coll = 3 AND k.id = s.id LIMIT 1) r ON true")
    if admit is None:
        return f'/* pipeshub:kg.listing_status_page */ {inner} ORDER BY {order(*PATH_SORT, direction, "s")}'
    return "/* pipeshub:kg.listing_status_admitted */ " + _admitted(inner, order(*PATH_SORT, direction, "w"), admit, marked=True)


def status_tally_sql(p: Params, viewer: dict[str, Any], app_id: str, states: str, boundary: dict[str, Any] | None, mark: str, *, read: bool) -> str:
    """:func:`tally_sql` of a window of :func:`status_page_sql`, by the rows' types: those the viewer's classes open and ``mark`` keeps, a condition on the columns :data:`_PATHED`, or (``read``) on the row
    itself. Each record's row is looked up in records_list_updated_path, which is in the order of the window: one part of it is read, not the table. As the first at or after its id, as
    :func:`keyed_rows`: as an equality any index on the connector looked as cheap for one of few rows by the statistics, and each record read all of them. By its id the few that are not there: a
    deleted one, one whose time kg does not hold alike (by that key alone: with the connector beside it, the plan for one of few rows by the statistics read all of its rows for each)."""
    cols = "r.*" if read else _PATHED
    window = (f"SELECT s.id, s.updated_ms, r.kind, r.folder, coalesce((({opens_sql(p, viewer)}) OR r.id = ANY({p.add(sorted(viewer['walked']))}::text[])) AND ({mark}), false) AS hit "
              f"FROM {_status_rows(p, app_id, states, boundary)} s LEFT JOIN LATERAL ("
              f"(SELECT {cols} FROM (SELECT * FROM kg.records r WHERE r.org_id = $1 AND r.app_sk = $2 AND {LIVE} AND r.kind = 3 AND r.updated_ms = s.updated_ms AND r.id COLLATE \"C\" >= s.id "
              f"ORDER BY r.id COLLATE \"C\" LIMIT 1) r WHERE r.id = s.id) UNION ALL "
              f"(SELECT {cols} FROM (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.coll = 3 AND k.id = s.id LIMIT 1) r WHERE r.app_sk = $2 AND {LIVE}) LIMIT 1) r ON true")
    return tally_sql(window, "w.id, w.updated_ms", order("updatedAt", "DESC", "prev", "w"), by_path=False)


def tally_sql(window: str, at: str, last: str, *, by_path: bool) -> str:
    """How many rows of ``window`` (a statement of rows with ``kind``, ``folder`` and ``hit``) are a ``hit``, by type: the rows themselves stay in the database. Every row of the answer carries the window's
    size and the columns ``at`` of its last row (the first in the order ``last``), past which the next window starts. ``by_path``: counted by their stored path too, with their keys (``sks``)."""
    by = "w.kind, w.folder" + (", w.path" if by_path else "")
    return (f"/* pipeshub:kg.listing_tally */ WITH w AS MATERIALIZED ({window}) SELECT l.*, c.* FROM (SELECT count(*) OVER () AS window_rows, {at} FROM w ORDER BY {last} LIMIT 1) l "
            f"LEFT JOIN (SELECT {by}, count(*) AS n{', array_agg(w.sk) AS sks' if by_path else ''} FROM w WHERE w.hit GROUP BY {by}) c ON true")


def window_size(got: list[Any], *, admitted: bool) -> int:
    """The rows a window of :func:`page_sql` read: its rows, or for an admitted window (``admit`` given) the count it carries."""
    return got[0]["window_rows"] if admitted and got else len(got)


def scan_sql(where: str, last: str) -> str:
    """The connector's candidates in key order, for the count: ``$3`` rows past the key ``last`` (a parameter)."""
    return f"/* pipeshub:kg.listing_scan */ SELECT r.sk, r.id, r.kind, r.folder FROM kg.records r WHERE r.org_id = $1 AND r.app_sk = $2 AND {LIVE}{where} AND r.sk > {last}::bigint ORDER BY r.sk LIMIT $3"


# The classes ``$3`` of the connector ``$2`` as one JSON object (id -> clauses), beside how many: each by a seek of the key (as ``read.CLASSES``), so that stale statistics cannot turn it into a read of the org.
CLASSES_OF = """/* pipeshub:kg.listing_classes_of */ SELECT count(*) AS n, coalesce(json_object_agg(c.id, c.clauses), '{}')::text AS doc FROM unnest($3::bigint[]) AS q(id)
    CROSS JOIN LATERAL (SELECT * FROM (SELECT k.id, k.app_sk, k.clauses FROM kg.scope_classes k WHERE k.org_id = $1 AND k.id >= q.id ORDER BY k.id LIMIT 1) s
        WHERE s.id = q.id AND s.app_sk = $2 OFFSET 0) c"""
# What kg itself decides for a row (as ``read.decide``): stamped (a path, a class), not hidden by a pending restamp and not a record of no connector. Every other row is the walk's.
DECIDED = "r.r13 IS FALSE AND r.path IS NOT NULL AND r.class_id IS NOT NULL AND r.fence_job IS NULL"


def keyed_rows(keys: str) -> str:
    """The rows of the sks ``keys`` as ``r``, each read by its key in a subquery of its own, as the first at or after the key: with sorts off only the key's index has that order. As an
    equality any index on the organisation looked as cheap while the statistics do not know it (a new one, in a table of others), and each key read the whole organisation."""
    return (f"unnest({keys}::bigint[]) AS q(sk) CROSS JOIN LATERAL (SELECT * FROM (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.sk >= q.sk ORDER BY k.sk LIMIT 1) s "
            "WHERE s.sk = q.sk OFFSET 0) r")


def undecided_sql(where: str, classes_param: str, keys: str | None = None) -> str:
    """The ids of the rows kg does not decide (or whose class names a literal kg cannot vouch for), for the walk: ``$3`` of them at most. ``keys``: a scope's sks, its rows
    read by their keys (:func:`keyed_rows`)."""
    if keys is not None:
        return (f"/* pipeshub:kg.listing_undecided */ SELECT r.id FROM {keyed_rows(keys)} WHERE r.app_sk = $2 AND {LIVE}{where} "
                f"AND (NOT ({DECIDED}) OR r.class_id = ANY({classes_param}::bigint[])) LIMIT $3")
    # Two disjoint reads, each by its own index: as one OR the plan read every row of the connector, or the organisation's fenced rows. The classes are read one key each
    # (records_list_class), so an empty list reads nothing. In key order, which of the indexes that start with the connector only those two give (records_app reads more rows
    # than records_undecided): estimated at a row or two, every such index costs the same, and the plan took the newest, reading the connector for the few rows of it.
    rows = f"SELECT r.id FROM kg.records r WHERE r.org_id = $1 AND r.app_sk = $2 AND {LIVE}{where}"
    return (f"/* pipeshub:kg.listing_undecided */ SELECT u.id FROM (({rows} AND NOT ({DECIDED}) ORDER BY r.sk LIMIT $3) "
            f"UNION ALL (SELECT r.id FROM unnest({classes_param}::bigint[]) AS c(id) CROSS JOIN LATERAL ({rows} AND {DECIDED} AND r.class_id = c.id ORDER BY r.sk LIMIT $3) r LIMIT $3)) u LIMIT $3")


def own_grant(a: str, granted: str, *, by_sk: bool) -> str:
    """Row ``a`` is one of the viewer's own grants ``granted``: kg keys (``by_sk``: grants read from kg, ``KhGrants``) or node ids."""
    return f"{a}.sk = ANY({granted}::bigint[])" if by_sk else f"{a}.id = ANY({granted}::text[])"


def _granted_rows(granted: str, *, by_sk: bool) -> str:
    """The rows ``r`` of the viewer's own grants ``granted``, each a seek of its key (the first row at or after it in the unique index, kept when it is the key: as read.BY_ID).
    A whole FROM item, its parentheses its own (as keyed_rows): never a statement apart from the one it is spliced into."""
    if by_sk:
        return (f"(SELECT DISTINCT g.sk FROM unnest({granted}::bigint[]) AS g(sk)) g CROSS JOIN LATERAL (SELECT * FROM (SELECT * FROM kg.records k "
                "WHERE k.org_id = $1 AND k.sk >= g.sk ORDER BY k.sk LIMIT 1) s WHERE s.sk = g.sk OFFSET 0) r")
    return (f"(SELECT DISTINCT g.id, c.coll FROM unnest({granted}::text[]) AS g(id) CROSS JOIN unnest('{{2,3}}'::smallint[]) AS c(coll)) g CROSS JOIN LATERAL ("
            "SELECT * FROM (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.coll = g.coll AND k.id >= g.id ORDER BY k.id LIMIT 1) s WHERE s.id = g.id OFFSET 0) r")


def opened_sql(classes: str, granted: str, *, by_sk: bool) -> str:
    """The live rows of the connector ``$2`` that the viewer may open, or that kg does not decide (``sks``): those of the classes ``classes`` (met with no grant of the row's own, or
    unvouched), the viewer's own grants, and the rows with no usable stamp. NULL when they are ``$3`` or more, which the indexes alone tell."""
    rows = f"SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.app_sk = $2 AND {LIVE}"
    return ("/* pipeshub:kg.listing_opened */ SELECT CASE WHEN count(*) < $3 THEN coalesce(array_agg(DISTINCT t.sk), '{}') END AS sks FROM (SELECT u.sk FROM ("
            f"(SELECT r.sk FROM unnest({classes}::bigint[]) AS c(id) CROSS JOIN LATERAL ({rows} AND r.class_id = c.id ORDER BY r.sk LIMIT $3) r LIMIT $3) "
            f"UNION ALL (SELECT r.sk FROM {_granted_rows(granted, by_sk=by_sk)} WHERE r.app_sk = $2 AND {LIVE} LIMIT $3) "
            f"UNION ALL ({rows} AND NOT ({DECIDED}) ORDER BY r.sk LIMIT $3)) u LIMIT $3) t")


def count_sql(where: str, plain: str, own: str, granted: str, unvouched: str, keys: str | None = None, *, by_sk: bool = False) -> str:
    """The rows kg admits, by type, each branch stopping at ``$3`` (the cap): a row whose class a clause of the viewer's grants meets with no grant of the row's own, or one that needs it and the row is granted.
    ``keys``: a scope's sks, its rows read by their keys (:func:`keyed_rows`)."""
    admits = f"NOT r.class_id = ANY({unvouched}::bigint[]) AND (r.class_id = ANY({plain}::bigint[]) OR (r.class_id = ANY({own}::bigint[]) AND {own_grant('r', granted, by_sk=by_sk)}))"
    if keys is not None:
        return (f"/* pipeshub:kg.listing_count */ SELECT t.kind, t.folder, count(*) AS n FROM (SELECT r.kind, r.folder FROM {keyed_rows(keys)} WHERE r.app_sk = $2 AND {LIVE}{where} "
                f"AND {DECIDED} AND {admits} LIMIT $3) t GROUP BY t.kind, t.folder")
    # Rows of a class met with no grant of the row's own: a range of records_list_class per class (in its order, so the plan is that index). Rows of a class that needs
    # the row's own grant: the viewer's grants, each by its key (such a class, @self alone, can hold most of a connector). In the connector's order, a count of a viewer
    # who reads a small share of it scanned most of it before the cap (at 2.5M records, 250,000 rows for 10,000 counted).
    cond = f"r.app_sk = $2 AND {LIVE}{where} AND {DECIDED} AND NOT r.class_id = ANY({unvouched}::bigint[])"
    return (f"/* pipeshub:kg.listing_count */ SELECT t.kind, t.folder, count(*) AS n FROM ("
            f"(SELECT r.kind, r.folder FROM (SELECT DISTINCT c.id FROM unnest({plain}::bigint[]) AS c(id)) c CROSS JOIN LATERAL ("
            f"SELECT r.kind, r.folder FROM kg.records r WHERE r.org_id = $1 AND r.class_id = c.id AND {cond} ORDER BY r.sk LIMIT $3) r LIMIT $3) "
            f"UNION ALL (SELECT r.kind, r.folder FROM {_granted_rows(granted, by_sk=by_sk)} WHERE {cond} AND r.class_id = ANY({own}::bigint[]) LIMIT $3) "
            "LIMIT $3) t GROUP BY t.kind, t.folder")


def exact_sql(p: Params, viewer: dict[str, Any], where: str, ranges: list[tuple[bytes, bytes, int]] | None = None, states: tuple[str, list[str]] | None = None, *, reads: bool = False) -> str:
    """:func:`count_sql` with no cap: every live row of the connector ``$2`` that the viewer's classes open and ``where`` keeps (and that is in one of ``states``, :func:`in_states`), by type, in
    records_list_updated_path alone, or (``reads``: a row's name, the groups that hide it) from the table. ``ranges``: of the rows below a start, those of each range of stored paths added (1) or taken away
    (-1), in records_below. ``$3``: NULL, the types are few."""
    opens, n = opens_sql(p, viewer), "count(*)"
    rows = f"kg.records r WHERE r.org_id = $1 AND r.app_sk = $2 AND {LIVE}"
    if ranges is not None:
        lo, hi, sign = (p.add(list(v)) for v in (zip(*ranges, strict=True) if ranges else ((), (), ())))
        rows = (f"(SELECT r.kind, r.folder, r.id, t.sign FROM unnest({lo}::bytea[], {hi}::bytea[], {sign}::int[]) AS t(lo, hi, sign) CROSS JOIN LATERAL (SELECT {_PATHED} FROM kg.records r "
                f"WHERE r.org_id = $1 AND r.path >= t.lo AND r.path < t.hi AND {LIVE}{where}{_FENCE}) r WHERE r.app_sk = $2 AND {opens}) r")
        n = "sum(r.sign)"
    elif reads:
        rows = f"(SELECT r.kind, r.folder, r.id FROM {rows}{where} AND {opens}) r"
    else:       # the conditions past the read (_FENCE): one of them would take it to another index (a type's, records_types) that holds less of the row, and each row to the table
        rows = f"(SELECT r.kind, r.folder, r.id FROM (SELECT {_PATHED} FROM {rows}{_FENCE}) r WHERE {opens}{where}) r"
    cols = "r.kind, r.folder" + (", r.sign" if ranges is not None else "")
    return (f"/* pipeshub:kg.listing_exact{'' if ranges is None else '_below'} */ SELECT r.kind, r.folder, {n} AS n FROM {in_states(p, states, rows, cols)} "
            "GROUP BY r.kind, r.folder LIMIT $3")


def class_admit(alias: str, p: Params, viewer: dict[str, Any], *, raw: bool = False) -> str:
    """What the viewer's classes open, as a condition on rows ``alias`` (the stamped, undelayed rows by class, and the few rows no class decides that the access check admitted).
    ``alias`` has the columns of the listing's window, or (``raw``) is a row of kg.records itself."""
    a = alias
    has_path, unfenced = (f"{a}.path IS NOT NULL", f"{a}.fence_job IS NULL") if raw else (f"{a}.has_path", f"NOT {a}.fenced")
    return (f"(({a}.r13 IS FALSE AND {has_path} AND {a}.class_id IS NOT NULL AND {unfenced} AND NOT {a}.class_id = ANY({p.add(viewer['unvouched'])}::bigint[]) "
            f"AND ({a}.class_id = ANY({p.add(viewer['plain'])}::bigint[]) OR ({a}.class_id = ANY({p.add(viewer['own'])}::bigint[]) AND {own_grant(a, p.add(viewer['granted']), by_sk=viewer.get('by_sk', False))}))) "
            f"OR {a}.id = ANY({p.add(sorted(viewer['walked']))}::text[]))")


# The children are read by the node's own ranges and the conditions on what the viewer may see apply on top of them: OFFSET 0 keeps the planner from pushing a class test into the
# read (it would then read every row of the class across the organisation and keep the node's children last).
_FENCE = " OFFSET 0"


def _limit(bound: str) -> str:
    """`` LIMIT <bound>``: built here, so that no bare clause text sits apart from its statement (``test_kg_copied_columns`` reads the module's texts in order)."""
    return f" LIMIT {bound}"


def _linked(parent: str, cols: str, live: str, limit: str = "", *, ordered: bool = False) -> str:
    """The live children of ``parent`` by a hierarchy link, as rows ``c``: the parent's links by the key of kg.links, each child by its own key, filtered before any ``limit`` (so no
    budget of links can stop short of a child that qualifies). OFFSET 0 keeps each read on its node. ``ordered``: the links in key order (the order of their index)."""
    by_key = " ORDER BY l.child_sk" if ordered else ""
    return (f"(SELECT c.* FROM (SELECT l.child_sk FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk = {parent} AND l.kind = 1{by_key} OFFSET 0) l "
            f"CROSS JOIN LATERAL ({cols} WHERE {live} AND c.sk = l.child_sk OFFSET 0) c{limit})")


def undecided_child(p: Params, unvouched: list[int], app_sk: int) -> str:
    """A child (a row ``c`` of :func:`arrows_sql`) that the classes do not decide: no stamp, a pending restamp, a placeholder, a class kg cannot vouch for, or another connector's."""
    return (f"NOT (c.r13 IS FALSE AND c.has_path AND c.class_id IS NOT NULL AND NOT c.fenced AND NOT c.placeholder AND NOT c.class_id = ANY({p.add(unvouched)}::bigint[]) "
            f"AND c.app_sk = {p.add(app_sk)})")


def arrows_sql(admit: str, undecided: str = "false", sample: int = 200) -> str:
    """For each container among ``$2`` (sks): whether it lists something when opened (``lists``): some child by a hierarchy edge (the primary parent or a hierarchy link: what a browse
    of the row lists; a granted record that only belongs to a group is the chain-top walk's, ``HELD``) that is live, not hidden (``$3``: ``not_hidden``) and open to the viewer (``admit``, a condition on a row ``c`` with
    the columns of the listing's window), exactly, with no sample of the children; and, of one that lists nothing by that, whether it has a child, a placeholder included, that
    ``undecided`` (a condition on ``c``) says the classes do not decide among its first ``sample`` children, read in the order :func:`children_of_sql` samples them (``undecided``:
    the rows whose sample the access check has to be asked about; the probe and the sample are the same children)."""
    live = "c.org_id = $1 AND c.kind IN (2, 3) AND NOT c.deleted AND NOT c.alien AND " + not_hidden("c", "$3")
    cols = "SELECT c.sk, c.id, c.placeholder, c.app_sk, c.r13, c.path IS NOT NULL AS has_path, c.class_id, c.fence_job IS NOT NULL AS fenced FROM kg.records c"
    def some(cond: str, limit: str = _FENCE, *, ordered: bool = False) -> str:      # the row's children first, the condition on them after (never a class read of the organisation)
        order = f' ORDER BY {name_prefix("c")}, c.id COLLATE "C"' if ordered else ""
        return (f"EXISTS (SELECT 1 FROM ({cols} WHERE {live} AND c.parent_sk = p.sk{order}{limit}) c WHERE {cond}) "
                f"OR EXISTS (SELECT 1 FROM {_linked('p.sk', cols, live, limit, ordered=ordered)} c WHERE {cond} OFFSET 0)")
    return (f"/* pipeshub:kg.listing_arrows */ SELECT p.sk, a.lists, CASE WHEN a.lists THEN false ELSE ({some(undecided, _limit(str(int(sample))), ordered=True)}) END AS undecided "
            f"FROM unnest($2::bigint[]) AS p(sk) CROSS JOIN LATERAL (SELECT ({some(f'NOT c.placeholder AND {admit}')}) AS lists{_FENCE}) a")


# The start of a browse by its id, with the connector it belongs to.
BROWSE_START = f"""/* pipeshub:kg.browse_start */ SELECT {COLS}, r.path, a.id AS app_id FROM kg.records r
    LEFT JOIN kg.node_keys a ON a.org_id = r.org_id AND a.sk = r.app_sk WHERE r.org_id = $1 AND r.coll = ANY('{{2,3}}'::smallint[]) AND r.id = $2 LIMIT 3"""
BROWSE_UP = f"/* pipeshub:kg.browse_up */ SELECT {COLS} FROM kg.records r WHERE r.org_id = $1 AND r.sk = ANY($2::bigint[])"
BROWSE_LIVE = "r.kind IN (2, 3) AND NOT r.deleted AND NOT r.alien"        # what a browse reads: placeholders too, for the way they hold to something readable
_LIVE_CHILD = "c.org_id = $1 AND c.kind IN (2, 3) AND NOT c.deleted AND NOT c.alien AND " + not_hidden("c", "$4")
LINKS_MAX = 5_000       # the linked children of one node a request reads (kg.links rows: a node's non-primary children); past it a browse is refused as too large
# The live linked children of the start ``$2`` not hidden (``$4``: ``not_hidden``), read once per request and handed to its statements: ``LINKS_MAX + 1`` at most (``$3``), counted
# among the children that qualify (a link to a deleted or hidden row takes nothing from the budget).
LINKED_CHILDREN = ("/* pipeshub:kg.browse_linked */ SELECT c.sk AS child_sk FROM "
                   + _linked("$2", "SELECT c.sk FROM kg.records c", _LIVE_CHILD, _limit("$3")) + " c")
# The classes of the live children of the sks ``$2`` by a hierarchy edge not hidden (``$4``: ``not_hidden``) (the children an arrow, a placeholder's walk and a count read of them), one row
# per child, ``$3`` at most in all.
CHILD_CLASSES = ("/* pipeshub:kg.browse_child_classes */ SELECT c.class_id FROM unnest($2::bigint[]) AS p(sk) CROSS JOIN LATERAL ("
                 f"(SELECT c.class_id FROM kg.records c WHERE {_LIVE_CHILD} AND c.parent_sk = p.sk) UNION ALL "
                 + _linked("p.sk", "SELECT c.class_id FROM kg.records c", _LIVE_CHILD) + ") c" + _limit("$3"))


def browse_scopes(links: str | None) -> list[tuple[str, str]]:
    """The children of the start ``$2`` as (rows, condition on ``r``) pairs: by the primary parent, a range of the children indexes, and, when it has linked children (``links``: the
    parameter that carries their keys, distinct: the key of kg.links), those by their keys (never the primary parent again, so no child is read twice). Each linked key is read
    by its primary key in a subquery of its own (a LIMIT keeps the planner from flattening it into a join): as ``r.sk = ANY(links)`` the planner could read the org's whole range
    of another index instead, when its estimate of the probes came out higher."""
    scopes = [(ROWS, f"r.parent_sk = $2 AND {BROWSE_LIVE}")]
    if links:
        scopes.append((f"unnest({links}::bigint[]) AS q(sk) CROSS JOIN LATERAL (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.sk = q.sk LIMIT 1) r",
                       f"r.parent_sk IS DISTINCT FROM $2 AND {BROWSE_LIVE}"))
    return scopes


# Whether the connector's stored depths (kg_0035, ``kg.depth``) may be read: positive depth_ready, read in the page's snapshot with its rows.
DEPTH_READY = "/* pipeshub:kg.listing_depth_ready */ SELECT coalesce((SELECT depth_ready > 0 FROM kg.projection_state WHERE org_id = $1 AND app_sk = $2), false)"
# The orders a depth-bounded listing reads by stored depth: the one each index of depth then order holds (records_depth_updated, kg_0036). updatedAt desc is the default
# order, the one navigation sends; another order reads the connector's order and tests each row's way up.
DEPTH_SORTS = frozenset({("updatedAt", "DESC")})


def depth_scopes(depth: int) -> list[tuple[str, ...]]:
    """The live rows of the connector ``$2`` within ``depth`` hops by their stored depth, as :func:`page_sql`'s ``scopes``: one range of records_depth_updated per depth, and the
    rows the walk from the connector does not reach (0: a record the hierarchy does not place, which each row's way up decides) as one more. Every range is an equality on
    the index, so no statistics can turn one into a read of the connector's order (as a range of NULLs did, with statistics from before the depths were written).
    A row of a depth range lies within the bound by its depth, so that range answers the mark (``hit``) as true: only the range of depth 0 asks each row's way up."""
    return [(ROWS, f"r.app_sk = $2 AND {LIVE} AND r.hdepth = {int(k)}", "true") for k in range(1, depth + 1)] + [(ROWS, f"r.app_sk = $2 AND {LIVE} AND r.hdepth = 0")]


def keyed_scope(keys: str) -> list[tuple[str, str]]:
    """The live rows of the connector ``$2`` among the sks ``keys``, as :func:`page_sql`'s ``scopes``: each read by its key in a subquery of its own (a LIMIT keeps the planner
    from flattening it into a join that reads the connector by an index of the order instead)."""
    return [(keyed_rows(keys), f"r.app_sk = $2 AND {LIVE}")]


def _children(cols: str, where: str, links: str | None, tail: str | None = None) -> str:
    tail = _limit("$3") if tail is None else tail
    return " UNION ALL ".join(f"(SELECT {cols} FROM {rows} WHERE r.org_id = $1 AND {sc}{where}{tail})" for rows, sc in browse_scopes(links))


def children_sql(where: str, links: str | None) -> str:
    """The children of the start ``$2`` by a hierarchy edge, ``$3`` rows at most, in no order (a browse sorts what it holds)."""
    return f"/* pipeshub:kg.browse_children */ SELECT * FROM ({_children(COLS, where, links)}) r LIMIT $3"


def _own_children(cols: str, where: str, parent: str = "$2") -> str:
    """The children of the start ``$2`` (or of ``parent``) by the primary parent, in the order of records_children_updated_class (kg_0042): that index holds each one's key, connector, class,
    type and leaf flag, so a read of no other column passes over any number of them without a read of the table. In its order, which only that index gives, so the plan is that index
    whatever the statistics say."""
    return f"SELECT {cols} FROM {ROWS} WHERE r.org_id = $1 AND r.parent_sk = {parent} AND {BROWSE_LIVE}{where} ORDER BY {order('updatedAt', 'DESC', 'next')}"


def children_held_sql(where: str, links: str | None, opened: str | None = None) -> str:
    """How many children the start ``$2`` has by a hierarchy edge, counted up to ``$3`` (``n``), and the children themselves when there are fewer than ``$3`` (one row of NULLs
    beside ``n`` when there are none or too many). ``opened``, a condition on ``r`` over the columns of the children index: of the children by the primary parent only those it
    keeps and those kg does not decide by their own row."""
    # Their keys first, each child tested once (the sidebar tests each for a child of its own): of a node with too many children not one row is read, nor the rows a sidebar leaves out.
    # Then the rows by their keys, in key order, which is about the order of the table.
    few = "(SELECT count(*) FROM w) < $3"
    linked = "".join(f" UNION ALL (SELECT {COLS} FROM {rows} WHERE r.org_id = $1 AND {sc}{where} AND {few}{_limit('$3')})" for rows, sc in browse_scopes(links)[1:])
    keys = f"{_own_children('r.sk', where)}{_limit('$3')}" if opened is None else (
        f"SELECT k.sk FROM (({_own_children('r.sk', f'{where} AND ({opened})')}{_limit('$3')}) UNION ({_undecided_children('r.sk', where)})) k{_limit('$3')}")
    return (f"/* pipeshub:kg.browse_children_held */ WITH w AS MATERIALIZED ({keys}), "
            f"c AS MATERIALIZED (SELECT * FROM ((SELECT {COLS} FROM (SELECT w.sk FROM w WHERE {few} ORDER BY w.sk{_FENCE}) q "
            f"CROSS JOIN LATERAL (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.sk = q.sk LIMIT 1) r){linked}) r{_limit('$3')}) "
            "SELECT n.n, c.* FROM (SELECT greatest((SELECT count(*) FROM w), (SELECT count(*) FROM c)) AS n) n LEFT JOIN c ON n.n < $3")


def browse_record_among_sql(where: str, links: str | None) -> str:
    """A row when a record (no group, no folder) is among the children of the start ``$2``."""
    one = f"{where} AND r.kind = 3 AND NOT r.folder"
    parts = [f"({_own_children('1', one)} LIMIT 1)", *(f"(SELECT 1 FROM {rows} WHERE r.org_id = $1 AND {sc}{one} LIMIT 1)" for rows, sc in browse_scopes(links)[1:])]
    return f"/* pipeshub:kg.browse_record_among */ SELECT * FROM ({' UNION ALL '.join(parts)}) r LIMIT $3"


def browse_dense_sql(where: str) -> str:
    """A row when one in four or more of the children of the start ``$2`` by the primary parent (of the first ``$3``) can hold something, by the leaf flag: a read of them in the page's order
    then meets one that does every few rows. From the children index alone."""
    return (f"/* pipeshub:kg.browse_dense */ SELECT 1 FROM ({_own_children('r.kind, r.folder, r.leaf', where)} LIMIT $3) r "
            "HAVING 4 * count(*) FILTER (WHERE r.kind = 2 OR r.folder OR r.leaf IS NOT TRUE) >= count(*)")


def browse_undecided_sql(where: str, classes_param: str, app_param: str, links: str | None, known_param: str | None = None) -> str:
    """The children of the start that kg does not decide (as :func:`undecided_sql`, or of another connector, whose classes are not this one's) or that are placeholders (listed only on
    the way to something readable): ``$3`` of them at most."""
    return f"/* pipeshub:kg.browse_undecided */ SELECT * FROM ({_children(COLS, where, links, _FENCE)}) r WHERE {_browse_undecided(classes_param, app_param, known_param)} LIMIT $3"


def _browse_undecided(classes_param: str, app_param: str, known_param: str | None = None) -> str:
    """A child (a row ``r`` with the columns of :data:`COLS`) the classes do not decide, of :func:`browse_undecided_sql`. ``known_param``: the classes read when not all of the
    connector's were (``class_sets`` with ``only``); a child of any other class is undecided too."""
    unknown = f" OR NOT r.class_id = ANY({known_param}::bigint[])" if known_param else ""
    return (f"(r.placeholder OR NOT r.r13 IS FALSE OR NOT r.has_path OR r.class_id IS NULL OR r.fenced OR r.class_id = ANY({classes_param}::bigint[]) OR "
            f"r.app_sk IS DISTINCT FROM {app_param}::bigint{unknown})")


# A live child kg does not decide by its own row (``_browse_undecided``'s placeholder and stamp tests, as raw columns): with a child of no connector, records_child_undecided's predicate.
_NOT_DECIDED = "(r.placeholder OR NOT (r.r13 IS FALSE AND r.path IS NOT NULL AND r.class_id IS NOT NULL AND r.fence_job IS NULL))"


def _undecided_children(cols: str, where: str, parent: str = "$2") -> str:
    """The children of the start ``$2`` (or of ``parent``) by the primary parent that kg does not decide by their own row, ``$3`` at most, found by records_child_undecided."""
    return f"SELECT {cols} FROM {ROWS} WHERE r.org_id = $1 AND r.parent_sk = {parent} AND {BROWSE_LIVE} AND ({_NOT_DECIDED} OR r.app_sk IS NULL){where}{_limit('$3')}"


def browse_undecided_probe_sql(where: str, app_param: str, links: str | None, classes_param: str | None = None) -> str:
    """:func:`browse_undecided_sql` when the classes read leave nothing else undecided (none unvouched, every class of the connector read): the children by the primary parent that
    kg does not decide and those of another connector (or of none), each found by its own index (records_child_undecided, records_child_app: a seek, not a pass over every
    child of a wide node), and the linked ones by their keys, tested whole (``classes_param``: the unvouched classes, given with ``links``). ``$3`` of them at most."""
    prim = f"r.org_id = $1 AND r.parent_sk = $2 AND {BROWSE_LIVE}"
    parts = [f"({_undecided_children(COLS, where)})",
             # the organisation's other connectors (their keys: a handful; a gone one's is dropped once nothing names it, kg.gone) and each one's children of the node, by records_child_app (its predicate's
             # ``app_sk IS NOT NULL`` spelt out, so that the planner proves it from the statement's text, not from the join). In the order of the connector (an array of the one, or the order would be
             # dropped as a constant's): the planner puts a connector's children of a node at a row or two, so any index on the parent looks as cheap, and passes over every child of a wide node
             f"(SELECT r.* FROM kg.node_keys a CROSS JOIN LATERAL (SELECT {COLS} FROM {ROWS} WHERE {prim} AND r.app_sk IS NOT NULL AND r.app_sk = ANY(ARRAY[a.sk]){where} "
             f"ORDER BY r.app_sk{_limit('$3')}) r "
             f"WHERE a.org_id = $1 AND a.coll = 1 AND a.sk <> {app_param}::bigint{_limit('$3')})"]
    if links:
        assert classes_param is not None
        rows, sc = browse_scopes(links)[1]
        parts.append(f"(SELECT * FROM (SELECT {COLS} FROM {rows} WHERE r.org_id = $1 AND {sc}{where}{_FENCE}) r WHERE {_browse_undecided(classes_param, app_param)}{_limit('$3')})")
    return f"/* pipeshub:kg.browse_undecided_probe */ SELECT * FROM ({' UNION '.join(parts)}) r{_limit('$3')}"


def browse_among_sql(where: str, links: str | None, keys: str) -> str:
    """The children of the start ``$2`` among the sks ``keys``, each read by its key: ``$3`` of them at most."""
    linked = f" OR r.sk = ANY({links}::bigint[])" if links else ""
    return f"/* pipeshub:kg.browse_among */ SELECT {COLS} FROM {keyed_rows(keys)} WHERE (r.parent_sk = $2{linked}) AND {BROWSE_LIVE}{where} LIMIT $3"


def browse_classes_sql(where: str, links: str | None) -> str:
    """The classes of the start's children (as :func:`browse_scopes` reads them), of ``$3`` children of each scope at most, as one array, and how many children that was."""
    parts = [f"({_own_children('r.class_id', where)}{_limit('$3')})",
             *(f"(SELECT r.class_id FROM {rows} WHERE r.org_id = $1 AND {sc}{where}{_limit('$3')})" for rows, sc in browse_scopes(links)[1:])]
    return ("/* pipeshub:kg.browse_classes */ SELECT coalesce(array_agg(DISTINCT r.class_id) FILTER (WHERE r.class_id IS NOT NULL), '{}') AS ids, count(*) AS n "
            f"FROM ({' UNION ALL '.join(parts)}) r")


def _browse_admitted(plain: str, own: str, granted: str, unvouched: str, app: str, a: str = "r", *, by_sk: bool = False) -> str:
    """A child (a row ``a`` with the columns of :data:`COLS`) the classes admit, of :func:`browse_count_sql`."""
    return (f"(NOT {a}.placeholder AND {a}.r13 IS FALSE AND {a}.has_path AND {a}.class_id IS NOT NULL AND NOT {a}.fenced AND NOT {a}.class_id = ANY({unvouched}::bigint[]) "
            f"AND {a}.app_sk = {app}::bigint AND "
            f"({a}.class_id = ANY({plain}::bigint[]) OR ({a}.class_id = ANY({own}::bigint[]) AND {own_grant(a, granted, by_sk=by_sk)})))")


def browse_count_sql(where: str, plain: str, own: str, granted: str, unvouched: str, app: str, links: str | None, *, by_sk: bool = False, left: str | None = None) -> str:
    """:func:`count_sql` over the children of the start: the ones of the connector ``app`` kg admits by class, by type, ``$3`` at most (another connector's child is the access
    check's, as :func:`browse_undecided_sql` hands it over: a class can be shared by two connectors). ``left``: the keys of the children no class decides, when the caller has all of them:
    the others are then told by their key, class and connector, which one index holds (:func:`_own_children`), instead of by what the table says of their stamps."""
    if left is None:
        rows = f"SELECT c.kind, c.folder FROM ({_children(_COUNTED, where, links, _FENCE)}) c WHERE {_browse_admitted(plain, own, granted, unvouched, app, 'c', by_sk=by_sk)} LIMIT $3"
    else:
        rows = _admitted_children("c.kind, c.folder", where, plain, own, granted, unvouched, app, links, by_sk=by_sk, left=left)
    return f"/* pipeshub:kg.browse_count */ SELECT t.kind, t.folder, count(*) AS n FROM (SELECT * FROM ({rows}) t LIMIT $3) t GROUP BY t.kind, t.folder"


_COUNTED = "r.kind, r.folder, r.sk, r.id, r.placeholder, r.r13, r.path IS NOT NULL AS has_path, r.class_id, r.fence_job IS NOT NULL AS fenced, r.app_sk"


def _open_class(a: str, plain: str, own: str, granted: str, unvouched: str, app: str, *, by_sk: bool) -> str:
    """A row ``a`` kg decides by its own row, of the connector ``app``, that its class admits: over columns the children index holds."""
    return (f"({a}.app_sk = {app}::bigint AND NOT {a}.class_id = ANY({unvouched}::bigint[]) "
            f"AND ({a}.class_id = ANY({plain}::bigint[]) OR ({a}.class_id = ANY({own}::bigint[]) AND {own_grant(a, granted, by_sk=by_sk)})))")


def _admitted_children(cols: str, where: str, plain: str, own: str, granted: str, unvouched: str, app: str, links: str | None, *, by_sk: bool, left: str) -> str:
    """``cols`` of the children ``c`` of the start that the classes admit, ``$3`` of each scope at most (``left``: as :func:`browse_count_sql`)."""
    parts = [f"(SELECT {cols} FROM ({_own_children('r.kind, r.folder, r.sk, r.id, r.class_id, r.app_sk', where)}{_FENCE}) c WHERE NOT c.sk = ANY({left}::bigint[]) "
             f"AND {_open_class('c', plain, own, granted, unvouched, app, by_sk=by_sk)} LIMIT $3)"]
    parts += [f"(SELECT {cols} FROM (SELECT {_COUNTED} FROM {rows} WHERE r.org_id = $1 AND {sc}{where}{_FENCE}) c "
              f"WHERE {_browse_admitted(plain, own, granted, unvouched, app, 'c', by_sk=by_sk)} AND NOT c.sk = ANY({left}::bigint[]) LIMIT $3)" for rows, sc in browse_scopes(links)[1:]]
    return " UNION ALL ".join(parts)


CONTAINER = " AND (r.kind = 2 OR r.folder)"


def browse_lit_sql(where: str, plain: str, own: str, granted: str, unvouched: str, app: str, links: str | None, *, by_sk: bool, left: str, stale: str, most: str) -> str:
    """The records among the children of the start that the classes admit, for a sidebar's total (:func:`arrows_sql` over every one of them): ``met``, how many were looked at (``$3`` of each scope at most), ``n``, how many of those have a child the classes admit, and
    ``rest``, the keys (``most`` at most) of those the classes leave open: with a child they do not decide (by its stamp, its connector, its class, a waiting change: ``stale``), or a linked
    one and none they admit. Any other opens on nothing. ``left``: as :func:`browse_count_sql`. Not for a connector with a group that hides its children. A record's children by one index."""
    def some(cond: str) -> str:
        return f"EXISTS (SELECT 1 FROM ({_own_children('r.sk, r.id, r.class_id, r.app_sk', '', 'c.sk')}{_FENCE}) k WHERE {cond})"
    waits = f"k.sk = ANY({stale}::bigint[])"
    how = (f"CASE WHEN EXISTS (SELECT 1 FROM ({_undecided_children('r.sk', '', 'c.sk')}) k) THEN 2 "
           f"WHEN {some(f'NOT {waits} AND ' + _open_class('k', plain, own, granted, unvouched, app, by_sk=by_sk))} THEN 1 "
           f"WHEN {some(f'{waits} OR k.app_sk <> {app}::bigint OR k.class_id = ANY({unvouched}::bigint[])')} "
           "OR EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk = c.sk AND l.kind = 1) THEN 2 ELSE 0 END")
    records = where.replace(WITH_CHILDREN_STAMPED, "r.leaf IS NOT TRUE") + " AND r.kind = 3 AND NOT r.folder"
    return ("/* pipeshub:kg.browse_lit */ SELECT count(*) AS met, count(*) FILTER (WHERE q.how = 1) AS n, "
            f"coalesce((array_agg(q.sk) FILTER (WHERE q.how = 2))[1:{most}::int], '{{}}') AS rest "
            f"FROM ({_admitted_children(f'c.sk, {how} AS how', records, plain, own, granted, unvouched, app, links, by_sk=by_sk, left=left)}) q")


def browse_once_sql(field_: str, sort_dir: str, direction: str, where: str, branches: list[str] | None, links: str | None, undecided: tuple[str, str, str],
                    admitted: tuple[str, str, str, str, str, str], known: str | None = None, *, by_sk: bool = False) -> str:
    """A wide node's first window, its undecided children and its count in one read of its children: the children (as :func:`browse_scopes` reads them, each by its own range or
    key) are read once into a materialized set, and the three are taken from it: ``undecided`` (:func:`browse_undecided_sql`: the unvouched classes, the connector, the limit)
    as an array of sks, ``admitted`` (:func:`browse_count_sql`: plain, own, granted, unvouched, the connector, the cap) as counts by type, and the window past ``branches`` in
    the sort order, ``$3`` rows, one row each (none when the window is empty: the arrays then come on one row of NULLs). When the undecided children reach the limit (the
    caller then takes the bounded paths: the window by the children index, the count of a sample) neither the count nor the window is read: the children are read only up to
    the undecided ones the limit takes, as :func:`browse_undecided_sql` reads them. ``known``: as :func:`_browse_undecided`."""
    unv, app, ulim = undecided
    plain, own, granted, unvouched, capp, cap = admitted
    past = f"({') OR ('.join(branches)})" if branches else "true"
    return (f"/* pipeshub:kg.browse_once */ WITH r AS MATERIALIZED ({_children(COLS, where, links, _FENCE)}) "
            f"SELECT x.undecided, x.counts, w.* FROM (SELECT u.undecided, CASE WHEN cardinality(u.undecided) < {ulim} THEN "
            f"(SELECT coalesce(json_agg(json_build_array(t.kind, t.folder, t.n)), '[]') FROM (SELECT z.kind, z.folder, count(*) AS n FROM "
            f"(SELECT r.kind, r.folder FROM r WHERE {_browse_admitted(plain, own, granted, unvouched, capp, by_sk=by_sk)} LIMIT {cap}) z GROUP BY z.kind, z.folder) t) END AS counts FROM "
            f"(SELECT (SELECT coalesce(array_agg(u.sk), '{{}}') FROM (SELECT r.sk FROM r WHERE {_browse_undecided(unv, app, known)} LIMIT {ulim}) u) AS undecided) u) x "
            f"LEFT JOIN LATERAL (SELECT r.* FROM r WHERE cardinality(x.undecided) < {ulim} AND ({past}) ORDER BY {order(field_, sort_dir, direction)} LIMIT $3) w ON true")


def children_of_sql(only: str = "", *, total: bool = False) -> str:
    """The children of each of the sks ``$2`` by a hierarchy edge, at most ``$3`` of each, not hidden (``$4``: ``not_hidden``) (``only``: a further condition on ``r``). With ``total``,
    ``$5`` rows at most in all: the parents in the order of ``$2``, each one's children by the primary parent in the order of the children index, then its linked ones in key order
    (the read stops at the bound, so a cut is the same on every run)."""
    live = f"r.org_id = $1 AND {BROWSE_LIVE} AND {not_hidden('r', '$4')}{only}"
    linked = (f"c.org_id = $1 AND {BROWSE_LIVE.replace('r.', 'c.')} AND {not_hidden('c', '$4')}{only.replace('r.', 'c.')}"
              " AND c.parent_sk IS DISTINCT FROM l_parent")
    return ("/* pipeshub:kg.browse_children_of */ SELECT p.sk AS parent, c.* FROM unnest($2::bigint[]) AS p(sk) CROSS JOIN LATERAL ("
            f"(SELECT {COLS} FROM kg.records r WHERE {live} AND r.parent_sk = p.sk ORDER BY {name_prefix()}, r.id COLLATE \"C\" LIMIT $3) "
            f"UNION ALL {_linked('p.sk', 'SELECT ' + COLS.replace('r.', 'c.') + ' FROM kg.records c', linked.replace('l_parent', 'p.sk'), _limit('$3'), ordered=True)}) c"
            + (_limit("$5") if total else ""))


# The nodes ``$2`` and what lies above them by the hierarchy (the primary parent and the hierarchy links) up to the nodes ``$4``, which are not read: each that a browse of its parent
# would read (live, not hidden: ``$3``, as ``not_hidden``), with its other parents (``linked``).
WAYS_UP = ("/* pipeshub:kg.listing_ways_up */ WITH RECURSIVE up(sk) AS (SELECT unnest($2::bigint[]) UNION SELECT n.p FROM up u CROSS JOIN LATERAL ("
           "SELECT x.parent_sk AS p FROM kg.records x WHERE x.org_id = $1 AND x.sk = u.sk AND x.kind IN (2, 3) AND x.parent_sk IS NOT NULL "
           "UNION ALL SELECT l.parent_sk FROM kg.links l WHERE l.org_id = $1 AND l.child_sk = u.sk AND l.kind = 1) n WHERE NOT n.p = ANY($4::bigint[])) "
           "SELECT r.sk, r.id, r.placeholder, r.parent_sk, r.r13, r.path IS NOT NULL AS has_path, r.class_id, r.fence_job IS NOT NULL AS fenced, r.app_sk, r.deleted, r.alien, "
           "ARRAY(SELECT l.parent_sk FROM kg.links l WHERE l.org_id = $1 AND l.child_sk = r.sk AND l.kind = 1) AS linked "
           f"FROM up CROSS JOIN LATERAL (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.sk = up.sk OFFSET 0) r WHERE {BROWSE_LIVE} AND {not_hidden('r', '$3')}")


# Of the nodes ``$3`` (sks), whose rows lie in the ranges ``$4`` to ``$5`` of stored paths (``kg.stamp``: the sks of the primary parents, root first, 8 bytes each; :func:`below_ranges`): ``n``, how many live
# rows those are, and the nodes of the connector ``$2`` that a hierarchy link puts under any of them, each with its own path (NULL while its stamps are hidden: it does not tell where the node is);
# under a node of the organisation whose path does not tell too. ``met``: at least ``$6`` when there are that many rows, and then no node is looked for. The links are looked up in links_more, as
# :data:`LINKED_PATHS` reads them.
LINKED_BELOW = f"""/* pipeshub:kg.listing_linked_below */ WITH b AS MATERIALIZED (SELECT r.sk, r.placeholder FROM unnest($4::bytea[], $5::bytea[]) AS t(lo, hi) CROSS JOIN LATERAL (
        SELECT r.sk, r.placeholder FROM kg.records r WHERE r.org_id = $1 AND r.path >= t.lo AND r.path < t.hi AND {BROWSE_LIVE} ORDER BY r.path, r.sk LIMIT $6) r LIMIT $6),
    f AS MATERIALIZED (SELECT u.sk FROM ((SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.fence_job IS NOT NULL ORDER BY r.fence_job, r.sk LIMIT $6)
        UNION ALL (SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.path IS NULL AND {BROWSE_LIVE} ORDER BY r.path, r.sk LIMIT $6)) u LIMIT $6)
    SELECT n.n, n.met, x.* FROM (SELECT count(*) FILTER (WHERE NOT b.placeholder) AS n, greatest(count(*), (SELECT count(*) FROM f)) AS met FROM b) n LEFT JOIN LATERAL (
        SELECT c.sk, CASE WHEN c.fence_job IS NULL THEN c.path END AS path FROM (SELECT b.sk FROM b UNION ALL SELECT f.sk FROM f UNION ALL SELECT unnest($3::bigint[])) p
        CROSS JOIN LATERAL (SELECT l.child_sk FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk = p.sk AND l.parent_sk > 0 AND l.kind = 1 OFFSET 0) l
        CROSS JOIN LATERAL (SELECT k.sk, k.app_sk, k.path, k.fence_job FROM kg.records k WHERE k.org_id = $1 AND k.sk = l.child_sk OFFSET 0) c WHERE c.app_sk = $2 AND n.met < $6 OFFSET 0) x ON true"""
# The hierarchy links between nodes of the connector ``$2``, each with the stored paths of both its ends (as above, NULL when one does not tell). The organisation's hierarchy links are few (a node's parents past the first) and have an
# index of their own (links_more, kg_0042, read by a statement that asks for ``parent_sk > 0``); ``n`` counts them up to ``$3``, and none is returned when there are that many. A child is read only when
# its parent is of the connector: most connectors hold few of the links, or none.
LINKED_PATHS = """/* pipeshub:kg.listing_linked_paths */ WITH l AS MATERIALIZED (SELECT l.child_sk, l.parent_sk FROM kg.links l WHERE l.org_id = $1 AND l.kind = 1 AND l.parent_sk > 0 LIMIT $3)
    SELECT n.n, x.* FROM (SELECT count(*) AS n FROM l) n
    LEFT JOIN LATERAL (SELECT l.child_sk, l.parent_sk, CASE WHEN c.fence_job IS NULL THEN c.path END AS path, CASE WHEN p.fence_job IS NULL THEN p.path END AS parent_path FROM l
        CROSS JOIN LATERAL (SELECT k.app_sk, k.path, k.fence_job FROM kg.records k WHERE k.org_id = $1 AND k.sk = l.parent_sk OFFSET 0) p
        CROSS JOIN LATERAL (SELECT k.app_sk, k.path, k.fence_job FROM kg.records k WHERE k.org_id = $1 AND k.sk = l.child_sk AND p.app_sk = $2 OFFSET 0) c
        WHERE c.app_sk = $2 AND p.app_sk = $2) x ON n.n < $3"""


def below_sql(p: Params, tops: dict[int, bytes]) -> str:
    """The row ``r`` is one of ``tops`` or hangs below one by its primary parents (``tops``: sk -> its stored path and itself, the start of the path of every row below it), by its own
    stored path (:data:`PATHLESS`: a row whose path does not tell)."""
    by_size: dict[int, list[bytes]] = {}
    for path in tops.values():
        by_size.setdefault(len(path), []).append(path)
    return (f"(r.sk = ANY({p.add(sorted(tops))}::bigint[])"
            + "".join(f" OR substring(r.path FROM 1 FOR {int(n)}) = ANY({p.add(paths)}::bytea[])" for n, paths in sorted(by_size.items())) + ")")


PATHLESS = "(r.path IS NULL OR r.fence_job IS NOT NULL)"      # no path, or one hidden while a restamp waits
# Two indexes of kg_0042 hold each live row's key, id, class, path, type, dates and size: records_list_updated_path in the listing's default order, records_below by the path, in which all
# that lies below a node is one range, whatever else the connector holds. What is below a start, of the rows the viewer's classes open, is found in the one or the other alone. In an index of
# another order each row looked at is a read of the table, one that a disk answers for a connector larger than the memory.
PATH_SORT = ("updatedAt", "DESC")
NEAR_SORTS = frozenset({"updatedAt", "createdAt", "sizeInBytes"})      # the orders of a column they hold
_PATHED = "r.sk, r.id, r.app_sk, r.class_id, r.path, r.kind, r.folder, r.record_type, r.updated_ms, r.created_ms, r.size_bytes"


def path_end(path: bytes) -> bytes:
    """The first stored path after all that start with ``path``."""
    return path[:-8] + (int.from_bytes(path[-8:], "big") + 1).to_bytes(8, "big")


def below_ranges(tops: dict[int, bytes]) -> tuple[list[bytes], list[bytes], list[int]]:
    """The stored paths of the rows below ``tops`` (as :func:`below_sql` takes them) as ranges, each from a path to the one it stops before and none of them within another, and those of ``tops``
    whose own rows lie in none."""
    lo: list[bytes] = []
    for path in sorted(tops.values()):      # a path sorts right before all that start with it
        if not lo or not path.startswith(lo[-1]):
            lo.append(path)
    apart = set(lo)
    return lo, [path_end(p) for p in lo], sorted(sk for sk, p in tops.items() if p in apart)


def past_row(ranges: tuple[list[bytes], list[bytes]], path: bytes, sk: int) -> tuple[list[bytes], list[int], list[bytes]]:
    """What is left of the ranges of :func:`below_ranges` past the row ``sk`` with the stored path ``path``, as :func:`near_tally_sql` takes them."""
    lo, hi = ranges
    k = next(i for i, end in enumerate(hi) if path < end)
    return [path, *lo[k + 1:]], [sk, *(-1 for _ in lo[k + 1:])], hi[k:]


def scope_below_sql(p: Params, tops: dict[int, bytes]) -> str:
    """Of the rows ``$2`` (sks), those that lie below ``tops`` by their stored paths, and those whose path does not tell, each with its primary parent."""
    return f"/* pipeshub:kg.listing_scope_below */ SELECT r.sk, r.parent_sk FROM {keyed_rows('$2')} WHERE {PATHLESS} OR {below_sql(p, tops)}"


def opens_sql(p: Params, viewer: dict[str, Any]) -> str:
    """The row ``r`` is one that :func:`class_admit` opens by its class, told by its class, key and id alone: none that no class decides (``left``)."""
    return (f"(r.class_id = ANY({p.add(viewer['plain'])}::bigint[]) OR (r.class_id = ANY({p.add(viewer['own'])}::bigint[]) AND {own_grant('r', p.add(viewer['granted']), by_sk=viewer['by_sk'])})) "
            f"AND NOT r.id = ANY({p.add(viewer['left'])}::text[])")


def _apart(p: Params, viewer: dict[str, Any], roots: list[int], cols: str) -> list[str]:
    """The live rows of the connector ``$2`` a page below a start looks at that no range of paths holds: the nodes ``roots``, and those no class decides that the access check admitted, wherever they are."""
    out = [f"SELECT {cols} FROM {_granted_rows(p.add(roots), by_sk=True)} WHERE r.app_sk = $2 AND {LIVE} AND {opens_sql(p, viewer)}"] if roots else []
    return out + ([f"SELECT {cols} FROM {_granted_rows(p.add(sorted(viewer['walked'])), by_sk=False)} WHERE r.app_sk = $2 AND {LIVE}"] if viewer["walked"] else [])


@dataclass(frozen=True)
class Near:
    """The rows a page below a start is made of (:func:`near_page_sql`): ``rows``, a FROM item of rows ``r`` with the columns :data:`_PATHED`, and ``cond`` on them. ``how`` the page's next ones are found:
    in the ``order`` of the index they are read in (:data:`PATH_SORT`), ``sorted`` by a column of it, or each ``read`` by its key first, for an order or a filter by name."""
    rows: str
    cond: str
    how: str


def near_in_order(p: Params, viewer: dict[str, Any], tops: dict[int, bytes], filters: dict[str, Any], *, by_state: bool = False) -> Near:
    """The rows below ``tops`` that the viewer's classes open and the filters on a row's own columns (:data:`NARROWED`) keep, met in the connector's :data:`PATH_SORT` order. ``by_state``: and the filter
    on the indexing status, asked of each by its key."""
    state = filters_sql({k: filters.get(k) for k in ("indexing_status", STATUS_KEPT)}, p) if by_state else ""
    return Near(f"(SELECT * FROM kg.records r WHERE r.org_id = $1 AND r.app_sk = $2 AND {LIVE}) r",
                f"(({opens_sql(p, viewer)} AND {below_sql(p, tops)}) OR r.id = ANY({p.add(sorted(viewer['walked']))}::text[])) AND {near_filters(p, filters, None)}{state}", "order")


def near_below(p: Params, viewer: dict[str, Any], tops: dict[int, bytes], start: int, filters: dict[str, Any], ids: list[str] | None, how: str,
               states: tuple[str, list[str]] | None = None) -> Near:
    """:func:`near_in_order`'s rows, read by the ranges of their paths. Only the records ``ids``, if given, or those in one of ``states`` (:func:`in_states`)."""
    lo, hi, roots = below_ranges(tops)
    rows = [f"SELECT {_PATHED} FROM unnest({p.add(lo)}::bytea[], {p.add(hi)}::bytea[]) AS t(lo, hi) CROSS JOIN LATERAL (SELECT {_PATHED} FROM kg.records r "
            f"WHERE r.org_id = $1 AND r.path >= t.lo AND r.path < t.hi AND {LIVE} OFFSET 0) r WHERE r.app_sk = $2 AND {opens_sql(p, viewer)}",
            *_apart(p, viewer, [sk for sk in roots if sk != start], _PATHED)]
    return Near(in_states(p, states, f"({' UNION ALL '.join(rows)}) r", _PATHED), near_filters(p, filters, ids), how)


def near_filters(p: Params, filters: dict[str, Any], ids: list[str] | None) -> str:
    """The filters on a row's own columns (:data:`NARROWED`), and the records ``ids`` alone, if given."""
    return "true" + filters_sql({k: filters.get(k) for k in NARROWED}, p) + (f" AND r.kind = 3 AND r.id = ANY({p.add(ids)}::text[])" if ids is not None else "")


def near_count_sql(near: Near) -> str:
    """How many rows ``near`` holds, up to ``$3``."""
    return f"/* pipeshub:kg.listing_near_count */ SELECT count(*) FROM (SELECT 1 FROM {near.rows} WHERE {near.cond} LIMIT $3) t"


def near_probe_sql(p: Params, direction: str, boundary: dict[str, Any] | None, near: Near) -> str:
    """Of the connector's next ``$3`` live rows in the order :data:`PATH_SORT`, how many there are (``n``) and how many ``near`` (:func:`near_in_order`) keeps (``hits``)."""
    o = order(*PATH_SORT, direction)
    branches = after(*PATH_SORT, direction, boundary, p) if boundary is not None else ["true"]
    reads = " UNION ALL ".join(f"(SELECT {_PATHED} FROM {near.rows} WHERE ({b}) ORDER BY {o} LIMIT $3)" for b in branches)
    return (f"/* pipeshub:kg.listing_near_probe */ SELECT count(*) AS n, count(*) FILTER (WHERE {near.cond}) AS hits "
            f"FROM (SELECT * FROM ({reads}) r ORDER BY {o} LIMIT $3) r")


def near_page_sql(p: Params, field_: str, sort_dir: str, direction: str, boundary: dict[str, Any] | None, near: Near, mark: str, admit: str) -> str:
    """:func:`page_sql` with a ``mark`` and an ``admit`` over the rows of ``near``: the next ``$3`` of them are found in the index and only those read by their keys; or (``read``) each is read by its key,
    and those of the mark are sorted and cut to ``$3``."""
    o = order(field_, sort_dir, direction)
    branches = after(field_, sort_dir, direction, boundary, p) if boundary is not None else []
    past, tail = f" AND (({') OR ('.join(branches)}))" if branches else "", _limit("$3")
    cols, kept = f"r.sk, r.{SORTS[field_][1]}, r.id", ""
    if near.how == "order":
        reads = [f"(SELECT {cols} FROM {near.rows} WHERE {near.cond}{f' AND ({b})' if b else ''} ORDER BY {o}{tail})" for b in (branches or [None])]
        found = reads[0] if len(reads) == 1 else f"(SELECT * FROM ({' UNION ALL '.join(reads)}) r ORDER BY {o}{tail})"
    elif near.how == "sorted":
        found = f"(SELECT {cols} FROM {near.rows} WHERE {near.cond}{past} ORDER BY {o}{tail})"
    else:
        # in the order of their keys, which is about the order of the table: rows read in another order meet a page of it again and again (99,000 rows: 74,700 page reads, or 22,600)
        found, kept, mark = f"(SELECT r.sk FROM {near.rows} WHERE {near.cond} ORDER BY r.sk{_FENCE})", f" WHERE ({mark}){past}", "true"
    inner = (f"SELECT {page_cols(field_)}, ({mark}) AS hit FROM {found} q CROSS JOIN LATERAL (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.sk = q.sk LIMIT 1) r{kept} "
             f"ORDER BY {o}{tail}")
    return "/* pipeshub:kg.listing_near */ " + _admitted(inner, order(field_, sort_dir, direction, "w"), admit, marked=True)


def near_tally_sql(p: Params, viewer: dict[str, Any], ranges: tuple[list[bytes], list[int], list[bytes]], cond: str, mark: str, *, read: bool) -> str:
    """:func:`tally_sql` of the next ``$3`` rows below a start that the viewer's classes open and ``cond`` (:func:`near_filters`) keeps, in the order of their paths, of which ``mark`` tells the listed ones:
    a condition on the columns :data:`_PATHED`, or (``read``) on the row itself. ``ranges``: what is left to count, each from past a path and a key to the path it stops before."""
    lo, sks, hi = (p.add(v) for v in ranges)
    rows = (f"SELECT r.* FROM unnest({lo}::bytea[], {sks}::bigint[], {hi}::bytea[]) AS t(lo, sk, hi) CROSS JOIN LATERAL (SELECT {_PATHED} FROM kg.records r WHERE r.org_id = $1 "
            f"AND (r.path, r.sk) > (t.lo, t.sk) AND r.path < t.hi AND {LIVE} ORDER BY r.path, r.sk{_FENCE}) r WHERE r.app_sk = $2 AND {opens_sql(p, viewer)} AND {cond} LIMIT $3")
    window = (f"SELECT r.sk, q.path, r.kind, r.folder, ({mark}) AS hit FROM ({rows}) q CROSS JOIN LATERAL (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.sk = q.sk LIMIT 1) r" if read else
              f"SELECT r.sk, r.path, r.kind, r.folder, ({mark}) AS hit FROM ({rows}) r")
    return tally_sql(window, "w.path AS at_path, w.sk AS at_sk", "w.path DESC, w.sk DESC", by_path=True)


def near_cut_sql(p: Params, viewer: dict[str, Any], tops: dict[int, bytes], where: str) -> str:
    """Of the rows below ``tops`` that the viewer's classes open and the conditions ``where`` keep, in the order of their paths, the one past the first ``$3``: none when there are no more."""
    lo, hi, _ = below_ranges(tops)
    return (f"/* pipeshub:kg.listing_near_cut */ SELECT r.path, r.sk FROM unnest({p.add(lo)}::bytea[], {p.add(hi)}::bytea[]) AS t(lo, hi) CROSS JOIN LATERAL (SELECT {_PATHED} FROM kg.records r "
            f"WHERE r.org_id = $1 AND r.path >= t.lo AND r.path < t.hi AND {LIVE} ORDER BY r.path, r.sk{_FENCE}) r WHERE r.app_sk = $2 AND {opens_sql(p, viewer)}{where} OFFSET $3 LIMIT 1")


def before_sql(p: Params, cut: list[Any]) -> str:
    """The condition that a row ``r`` comes before the row of :func:`near_cut_sql`, if there is one. What lies above a row comes before it."""
    return "".join(f" AND (r.path, r.sk) < ({p.add(c['path'])}::bytea, {p.add(c['sk'])}::bigint)" for c in cut)


def near_stops_sql(p: Params, viewer: dict[str, Any], tops: dict[int, bytes], before: str = "") -> str:
    """Of the rows below ``tops`` that the viewer's classes open (and that come ``before`` one, :func:`before_sql`), the parents that are no such row themselves (``sk``, and the stored path of what hangs
    from it, which ends in it), ``$3`` at most: a placeholder, a node closed to the viewer, one no class decides, a top. Every other node above such a row is open, so only these can stop the walk down to
    it."""
    lo, hi, _ = below_ranges(tops)
    rows = (f"unnest({p.add(lo)}::bytea[], {p.add(hi)}::bytea[]) AS t(lo, hi) CROSS JOIN LATERAL (SELECT {_PATHED} FROM kg.records r WHERE r.org_id = $1 AND r.path >= t.lo AND r.path < t.hi "
            f"AND {LIVE}{before}{_FENCE}) r WHERE r.app_sk = $2 AND {opens_sql(p, viewer)}")
    last = "('x' || encode(substring(u.path FROM octet_length(u.path) - 7 FOR 8), 'hex'))::bit(64)::bigint"
    return (f"/* pipeshub:kg.listing_near_stops */ SELECT {last} AS sk, u.path FROM (SELECT DISTINCT r.path FROM {rows}) u "
            f"WHERE NOT EXISTS (SELECT 1 FROM (SELECT r.sk FROM {rows}) o WHERE o.sk = {last}) LIMIT $3")


def near_apart_sql(p: Params, viewer: dict[str, Any], roots: list[int], where: str, ids: list[str] | None) -> str:
    """The rows below a start that :func:`near_tally_sql` does not read (:func:`_apart`), those the conditions ``where`` (and ``ids``, as :func:`near_filters`) keep, each with its primary parent."""
    return ("/* pipeshub:kg.listing_near_apart */ SELECT r.sk, r.parent_sk, r.kind, r.folder FROM ("
            + " UNION ALL ".join(_apart(p, viewer, roots, "r.*")) + f") r WHERE {near_filters(p, {}, ids)}{where} LIMIT $3")


# The granted rows of a connector (``$3``) among ids ``$2`` that a browse may list as chain-tops: live, of the organisation, no placeholder, OPEN (``_kh_v3_chain_top_groups``).
# The access rule is the graph's: a copied column kg may hold empty for a row it refused (kg.project). Each row's graph node is read by its key, in a subquery of its own (LIMIT keeps
# it one: the planner cannot turn it into a join): as a join, the rule (an expression with no statistics, estimated at the planner's default 0.5 %) made the org's graph nodes look
# like a few rows, and the plan read every node of the org and probed kg for each, or with no statistics for the org yet read all its nodes again for each granted row.
CHAIN_GRANTED = """/* pipeshub:kg.chain_granted */ SELECT r.sk, r.id, r.kind, r.parent_sk, r.group_sk FROM kg.records r
    CROSS JOIN LATERAL (SELECT n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = (CASE r.coll WHEN 2 THEN 'recordGroups' ELSE 'records' END) AND n.id = r.id LIMIT 1) n
    WHERE r.org_id = $1 AND r.coll = ANY('{2,3}'::smallint[]) AND r.id = ANY($2::text[]) AND r.app_sk = (SELECT a.sk FROM kg.node_keys a WHERE a.org_id = $1 AND a.coll = 1 AND a.id = $3)
      AND NOT r.deleted AND NOT r.placeholder AND NOT r.alien AND coalesce(n.doc->>'accessRule', 'OPEN') = 'OPEN'"""
# The rows among ids ``$2`` of the connector ``$3`` that ``CHAIN_GRANTED`` could return, with their sort keys and nothing of the graph: the root's bounded chain-top walk orders the
# grants by them and decides them a window at a time (``KhBrowseMixin._kh_root_tops_walked``).
CHAIN_ORDER = """/* pipeshub:kg.chain_order */ SELECT r.sk, r.id, r.name_key, r.name_sort, r.updated_ms, r.created_ms, r.size_bytes FROM kg.records r
    WHERE r.org_id = $1 AND r.coll = ANY('{2,3}'::smallint[]) AND r.id = ANY($2::text[]) AND r.app_sk = (SELECT a.sk FROM kg.node_keys a WHERE a.org_id = $1 AND a.coll = 1 AND a.id = $3)
      AND NOT r.deleted AND NOT r.placeholder AND NOT r.alien"""
CHAIN_ROWS = """/* pipeshub:kg.chain_rows */ SELECT r.sk, r.id, r.kind, r.parent_sk, r.group_sk, r.deleted FROM kg.records r
    WHERE r.org_id = $1 AND r.coll = ANY('{2,3}'::smallint[]) AND r.id = ANY($2::text[])"""
CHAIN_BY_SK = "/* pipeshub:kg.chain_by_sk */ SELECT r.sk, r.kind, r.parent_sk, r.deleted, r.alien FROM kg.records r WHERE r.org_id = $1 AND r.sk = ANY($2::bigint[])"
# The ids and collections of the nodes ``$2`` (sks) as three arrays in one row: the root's chain-top read asks it for every grant of the viewer (``KhBrowseMixin._kh_root_tops``).
# Each key a seek of node_keys' unique sk index (under reader.seeks, whatever the statistics).
KEYS_OF = """/* pipeshub:kg.keys_of */ SELECT coalesce(array_agg(k.sk), '{}') AS sks, coalesce(array_agg(k.coll), '{}') AS colls, coalesce(array_agg(k.id), '{}') AS ids
    FROM unnest($2::bigint[]) AS q(sk)
    CROSS JOIN LATERAL (SELECT * FROM (SELECT * FROM kg.node_keys n WHERE n.org_id = $1 AND n.sk >= q.sk ORDER BY n.sk LIMIT 1) s WHERE s.sk = q.sk OFFSET 0) k"""
APP_KEY = "/* pipeshub:kg.app_key */ SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = $2"
# Of the nodes $2 (sks), the record groups: from records_groups alone, which is small (a connector has few groups), where a key of node_keys or a row each is a read of a random block.
ON_GROUPS = "/* pipeshub:kg.listing_on_groups */ SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.kind = 2 AND r.sk = ANY($2::bigint[])"
# The groups that hold a record among ids ``$2`` (as its group or by a group link) that could be a chain-top: read once per request by key from the grants.
HELD_ANY = """/* pipeshub:kg.listing_held_any */ SELECT DISTINCT g.sk FROM kg.records c
    CROSS JOIN LATERAL (SELECT c.group_sk AS sk UNION ALL SELECT l.parent_sk FROM kg.links l WHERE l.org_id = $1 AND l.child_sk = c.sk AND l.kind = 2) g
    WHERE c.org_id = $1 AND c.coll = 3 AND c.id = ANY($2::text[]) AND NOT c.deleted AND NOT c.placeholder AND NOT c.alien
      AND g.sk IS NOT NULL"""
# The groups among ``$2`` that hold a record among ids ``$3`` (as its group or by a group link) that could be a chain-top: the cheap test behind a group's arrow, settled by the
# request's chain-top placements (``_kh_held_lists``); it never says no to a real chain-top.
HELD = """/* pipeshub:kg.listing_held */ SELECT DISTINCT g.sk FROM kg.records c
    CROSS JOIN LATERAL (SELECT c.group_sk AS sk UNION ALL SELECT l.parent_sk FROM kg.links l WHERE l.org_id = $1 AND l.child_sk = c.sk AND l.kind = 2) g
    WHERE c.org_id = $1 AND c.coll = 3 AND c.id = ANY($3::text[]) AND NOT c.deleted AND NOT c.placeholder AND NOT c.alien
      AND g.sk = ANY($2::bigint[])"""
# The records the hierarchy does not place (no hierarchy parent) that belong to one of the groups $2 (sks) or to the App $3 (a belongs-to edge, which kg does not copy): $4 at most.
UNPLACED = """/* pipeshub:kg.listing_unplaced */ SELECT r.sk FROM (
    SELECT m.sk FROM unnest($2::bigint[]) g(sk) CROSS JOIN LATERAL (SELECT c.sk FROM kg.records c WHERE c.org_id = $1 AND c.group_sk = g.sk AND c.kind = 3 OFFSET 0) m
    UNION SELECT l.child_sk FROM kg.links l WHERE l.org_id = $1 AND l.kind = 2 AND l.parent_sk = ANY($2::bigint[])
    UNION SELECT k.sk FROM graph.edges e JOIN kg.records k ON k.org_id = e.org_id AND k.coll = 3 AND k.id = e.from_id
      WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.to_id = $3 AND e.to_coll = 'apps' AND e.from_coll = 'records') c
  JOIN kg.records r ON r.org_id = $1 AND r.sk = c.sk
  WHERE r.kind = 3 AND r.parent_sk IS NULL AND NOT EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = $1 AND l.child_sk = r.sk AND l.kind = 1) LIMIT $4"""
# The hierarchy children of each of the sks $2 (by the primary parent and by a hierarchy link): groups and records whatever their state (deleted, another organisation's, a
# placeholder), as the structure is walked when a flatten's depth is bounded; $3 rows at most.
HIER_CHILDREN = """/* pipeshub:kg.listing_hier_children */ SELECT c.sk, c.kind FROM unnest($2::bigint[]) AS p(sk) CROSS JOIN LATERAL (
    SELECT c.sk, c.kind FROM kg.records c WHERE c.org_id = $1 AND c.parent_sk = p.sk AND c.kind IN (2, 3) OFFSET 0) c
  UNION ALL SELECT c.sk, c.kind FROM unnest($2::bigint[]) AS p(sk) CROSS JOIN LATERAL (SELECT l.child_sk FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk = p.sk AND l.kind = 1 OFFSET 0) l
    JOIN kg.records c ON c.org_id = $1 AND c.sk = l.child_sk AND c.kind IN (2, 3)
  LIMIT $3"""



def _reaches(a: str, frontier: str, hops: int) -> str:
    """The row ``a`` (a group or a record) lies 1 to ``hops`` hierarchy hops below a node of ``frontier`` (a parameter of sks): an upward walk over what :data:`HIER_CHILDREN` reads
    downward (the primary parent, and the parents by a hierarchy link), through any node, a deleted one too. One hop is a test of the row's own columns and a seek of links_child;
    each further hop a seek of the node's key and of links_child."""
    if hops < 1:
        return "false"
    if hops == 1:
        return (f"({a}.parent_sk = ANY({frontier}::bigint[]) OR EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = $1 AND l.child_sk = {a}.sk AND l.kind = 1 "
                f"AND l.parent_sk = ANY({frontier}::bigint[])))")
    return (f"EXISTS (WITH RECURSIVE up(sk, h) AS (SELECT {a}.parent_sk, 1 WHERE {a}.parent_sk IS NOT NULL "
            f"UNION SELECT l.parent_sk, 1 FROM kg.links l WHERE l.org_id = $1 AND l.child_sk = {a}.sk AND l.kind = 1 "
            "UNION SELECT n.p, u.h + 1 FROM up u CROSS JOIN LATERAL ("
            "SELECT x.parent_sk AS p FROM kg.records x WHERE x.org_id = $1 AND x.sk = u.sk AND x.kind IN (2, 3) AND x.parent_sk IS NOT NULL "
            "UNION ALL SELECT l.parent_sk FROM kg.links l WHERE l.org_id = $1 AND l.child_sk = u.sk AND l.kind = 1 "
            "AND EXISTS (SELECT 1 FROM kg.records x WHERE x.org_id = $1 AND x.sk = u.sk AND x.kind IN (2, 3))) n "
            f"WHERE u.h < {int(hops)}) SELECT 1 FROM up WHERE up.sk = ANY({frontier}::bigint[]))")


def within_sql(p: Params, app_id: str, shallow: list[int], frontier: list[int], hops: int) -> str:
    """Row ``r`` is one of the rows ``_kh_flat_within`` lists for a depth bound whose rows are too many to carry, from the levels it could carry: ``shallow`` the rows of the
    first ``k`` levels, ``frontier`` the rows of level ``k`` (the connector itself when ``k`` is 0) and ``hops`` the bound less ``k``. A row within the bound is one of the
    first levels or reaches level ``k`` in at most ``hops`` hops (its way up to the connector passes there); a record the hierarchy does not place (as :data:`UNPLACED`)
    belongs to the connector, or to a group that is one of the first levels or reaches level ``k`` in at most ``hops - 1`` hops."""
    s = p.add(list(shallow))
    f = p.add(list(frontier)) if hops >= 1 else "NULL"      # no hop left: nothing is read of the frontier (an unused parameter has no type)
    groups = (f"EXISTS (SELECT 1 FROM (SELECT r.group_sk AS sk UNION SELECT l.parent_sk FROM kg.links l WHERE l.org_id = $1 AND l.child_sk = r.sk AND l.kind = 2) gs "
              f"JOIN kg.records g ON g.org_id = $1 AND g.sk = gs.sk AND g.kind = 2 WHERE g.sk = ANY({s}::bigint[]) OR {_reaches('g', f, hops - 1)})")
    unplaced = ("r.kind = 3 AND r.parent_sk IS NULL AND NOT EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = $1 AND l.child_sk = r.sk AND l.kind = 1) AND ("
                "(r.coll = 3 AND EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'belongsTo' AND e.from_id = r.id AND e.from_coll = 'records' "
                f"AND e.to_id = {p.add(app_id)} AND e.to_coll = 'apps')) OR {groups})")
    return f"(r.sk = ANY({s}::bigint[]) OR {_reaches('r', f, hops)} OR ({unplaced}))"

