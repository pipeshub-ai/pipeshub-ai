"""Code graph, pipeline stage states and staged-indexing state.

Code edges (CALLS, IMPORTS, INHERITS, CONTAINS, ...) are record links: ``nodeRelations`` rows between symbol blocks (``blocks``) or records,
the link type in ``ekey`` and in the edge document. Stage states are keyed documents (``stageStates``) with compare-and-set. Reads are bound
to the ambient org; the per-record access filter sits in the agent tools (``RecordAccess``), as it does on Neo4j.
"""
from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, ClassVar

from app.config.constants.arangodb import CollectionNames, ProgressStatus, RecordTypes
from app.core import org_context
from app.core.org_context import current_or_system, current_org_id, org_optional
from app.models.entities import repo_key
from app.modules.indexing.record_diagnostics import WriteKind, sql_patch, with_run_patch
from app.services.graph_db.common.chunk_budget import (
    POSTGRES_BYTES_PER_KEY,
    chunk_keys,
    postgres_budget_bytes,
)
from app.services.graph_db.common.record_visibility import indexed_copy_fields
from app.services.graph_db.common.uncalled_scan import Candidate, find_uncalled
from app.services.graph_db.interface.graph_db_provider import CodeFileInfo, ScopeCursor
from app.services.graph_db.postgres.base import (
    _LINK_COLLS,
    VETTED_BOUND,
    PgBase,
    _arango,
    _doc,
    _edge_scope,
    _ekey,
    _field,
    _j,
)
from app.utils import error_class
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator, Sequence

    from app.core.db import Tx

_LINKS = CollectionNames.NODE_RELATIONS.value
_STAGES = CollectionNames.STAGE_STATES.value
_BLOCKS = CollectionNames.BLOCKS.value
_POINTERS = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
_LINK_ENDS = ("records", _BLOCKS)  # a code link ends on a record (whole file) or a block (symbol)


def _prefix_scope(collection: str, field_name: str, prefix: str, filters: dict | None, org: str, limit: int) -> tuple[str, str] | None:
    """``(connector, record group or '')`` when ``graph.code_files_by_prefix`` answers this prefix read (code-file paths within a connector, and
    maybe one record group, of the bound org), within the arguments it accepts; None for any other read."""
    f = filters or {}
    conn, group = f.get("connectorId"), f.get("recordGroupId", "-")
    # The function reads the bound org only: a filter naming another org keeps the plain statement, which answers it with nothing.
    if (collection, field_name) != ("codeFiles", "filePath") or not set(f) <= {"orgId", "connectorId", "recordGroupId"} \
            or any(k == "orgId" and v != org for k, v in f.items()):
        return None
    if not (isinstance(conn, str) and 0 < len(conn) <= 200 and isinstance(group, str) and 0 < len(group) <= 200 and len(prefix) <= 4096 and 0 < limit <= 20000):
        return None
    return conn, "" if "recordGroupId" not in f else group


def _filters(filters: dict | None, in_filters: dict | None = None) -> list:
    """The three parameters of the fixed filter predicate: equality keys, their JSON values, and the membership filters as one JSON object.
    Empty ones constrain nothing (a missing property equals null only through ``IS DISTINCT FROM``, as before)."""
    keys = list(filters or {})
    return [[_field(k) for k in keys], [_j((filters or {})[k]) for k in keys], _j({_field(k): list(v) for k, v in (in_filters or {}).items()})]


def _records_by_group(collection: str, filters: dict[str, Any] | None, in_filters: dict[str, list[Any]] | None) -> tuple[str, list[str] | None, str | None] | None:
    """The arguments of ``graph.records_count_by_group`` (``records_exist_by_group``) when ``count_nodes_by_filters`` (``has_nodes_by_filters``) asks exactly
    what it answers (the records of one group, optionally at some statuses, optionally with the org the record carries), else None. Anything else (another key, a value that is not a string) stays on the generic statement."""
    filters = filters or {}
    group = filters.get("recordGroupId")
    if collection != CollectionNames.RECORDS.value or not isinstance(group, str) or not 1 <= len(group) <= 200 or not set(filters) <= {"recordGroupId", "orgId"}:
        return None
    doc_org = filters.get("orgId")
    if "orgId" in filters and not (isinstance(doc_org, str) and 1 <= len(doc_org) <= 200):
        return None
    if not set(in_filters or {}) <= {"indexingStatus"}:
        return None
    statuses = (in_filters or {}).get("indexingStatus")
    if statuses is not None and not (isinstance(statuses, list) and len(statuses) <= 64 and all(isinstance(v, str) and 1 <= len(v) <= 200 for v in statuses)):
        return None
    return group, statuses, doc_org


def _like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _retired(v: Any) -> list:  # noqa: ANN401
    """The retired revisions of a pointer: a list, or a JSON string of one (as the Neo4j provider decodes it); anything else is none."""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return v if isinstance(v, list) else []


def _same_end(a: str, b: str) -> bool:
    """Two names of an edge end are one end when equal or when one leaves the collection out."""
    return a == b or "" in (a, b)


def _ends(keys: list[str]) -> tuple[list[str], list[str]]:
    """``coll/id`` keys as parallel arrays; a bare id has an empty collection (any)."""
    parts = [k.split("/", 1) if "/" in k else ["", k] for k in dict.fromkeys(keys)]
    return [p[0] for p in parts], [p[1] for p in parts]


def _neighbour(r: Any, key: str, coll: str) -> dict[str, Any]:  # noqa: ANN401
    d = _doc(r["doc"])
    return {"collection": coll, "key": key, "relationshipType": r["rel"], "sourceLineNumber": d.get("sourceLineNumber"),
            "sourceColumnNumber": d.get("sourceColumnNumber"), "provenance": d.get("provenance"), "line": d.get("line"),
            "confidence": d.get("confidence"), "binding": d.get("binding")}



# One page of a hop read, in the order the cursor names: (anchor, direction, neighbour collection, neighbour id, relationship type, edge collection, edge key), each byte-wise ("C").
# The cursor is ``v2:`` and that tuple's fields, escaped and joined by chr(1) (see ``_cursor``), so any id round-trips and the order is the tuple's throughout; the statements below take its fields
# as bounds, they do not compare a string. Every branch reads one anchor range of one partial index in that order (``edges_by_neighbour_in`` / ``_out``: the anchor, then the neighbour's collection and id), so a
# page of a node of any degree reads about a page of rows and not all its edges when most of the anchor's edges are of the asked types (a selective type filter reads past
# the anchor's other edges in that range): the branches of the anchor the cursor is in carry its position as an index bound, those of the
# anchors after it start from their first edge. Each returns at most a page, and the page is the first ``limit`` of what they return together.
_NEIGHBOUR_ORDER = ('anchor COLLATE "C", dir COLLATE "C", coll COLLATE "C", key COLLATE "C", rel COLLATE "C", edge_coll COLLATE "C", ekey COLLATE "C"')
_HOP_PAGE_SQL = """/* pipeshub:graph.get_neighbors_for_nodes_by_relationship_types */ SELECT x.anchor, x.coll, x.key, x.dir, x.rel, x.doc, x.edge_coll, x.ekey FROM (
  (SELECT e.from_id AS anchor, 'outbound' AS dir, e.to_coll AS coll, e.to_id AS key, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) AS rel, e.coll AS edge_coll, e.ekey, e.doc
     FROM graph.edges e WHERE $8::bool AND e.org_id = $1 AND e.coll IN ('nodeRelations', 'recordLinks') AND e.from_coll = $2 AND e.from_id COLLATE "C" = $9::text
       AND (e.to_coll COLLATE "C", e.to_id COLLATE "C") >= ($10::text, $11::text)
       AND (e.to_coll COLLATE "C", e.to_id COLLATE "C", coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) COLLATE "C", e.coll COLLATE "C", e.ekey COLLATE "C")
           > ($10::text, $11::text, $12::text, $13::text, $14::text)
       AND coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($3::text[])
     ORDER BY e.to_coll COLLATE "C", e.to_id COLLATE "C", coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) COLLATE "C", e.coll COLLATE "C", e.ekey COLLATE "C" LIMIT $4)
  UNION ALL
  (SELECT e.from_id, 'outbound', e.to_coll, e.to_id, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')), e.coll, e.ekey, e.doc
     FROM graph.edges e WHERE $5::bool AND e.org_id = $1 AND e.coll IN ('nodeRelations', 'recordLinks') AND e.from_coll = $2 AND e.from_id COLLATE "C" = ANY($15::text[])
       AND coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($3::text[])
     ORDER BY e.from_id COLLATE "C", e.to_coll COLLATE "C", e.to_id COLLATE "C", coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) COLLATE "C", e.coll COLLATE "C", e.ekey COLLATE "C" LIMIT $4)
  UNION ALL
  (SELECT e.to_id, 'inbound', e.from_coll, e.from_id, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')), e.coll, e.ekey, e.doc
     FROM graph.edges e WHERE $16::bool AND e.org_id = $1 AND e.coll IN ('nodeRelations', 'recordLinks') AND e.to_coll = $2 AND e.to_id COLLATE "C" = $17::text
       AND NOT ($7::bool AND e.from_coll = e.to_coll AND e.from_id = e.to_id)
       AND (e.from_coll COLLATE "C", e.from_id COLLATE "C") >= ($18::text, $19::text)
       AND (e.from_coll COLLATE "C", e.from_id COLLATE "C", coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) COLLATE "C", e.coll COLLATE "C", e.ekey COLLATE "C")
           > ($18::text, $19::text, $20::text, $21::text, $22::text)
       AND coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($3::text[])
     ORDER BY e.from_coll COLLATE "C", e.from_id COLLATE "C", coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) COLLATE "C", e.coll COLLATE "C", e.ekey COLLATE "C" LIMIT $4)
  UNION ALL
  (SELECT e.to_id, 'inbound', e.from_coll, e.from_id, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')), e.coll, e.ekey, e.doc
     FROM graph.edges e WHERE $6::bool AND e.org_id = $1 AND e.coll IN ('nodeRelations', 'recordLinks') AND e.to_coll = $2 AND e.to_id COLLATE "C" = ANY($23::text[])
       AND NOT ($7::bool AND e.from_coll = e.to_coll AND e.from_id = e.to_id)
       AND coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($3::text[])
     ORDER BY e.to_id COLLATE "C", e.from_coll COLLATE "C", e.from_id COLLATE "C", coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) COLLATE "C", e.coll COLLATE "C", e.ekey COLLATE "C" LIMIT $4)
) x(anchor, dir, coll, key, rel, edge_coll, ekey, doc) ORDER BY x.anchor COLLATE "C", x.dir COLLATE "C", x.coll COLLATE "C", x.key COLLATE "C", x.rel COLLATE "C", x.edge_coll COLLATE "C", x.ekey COLLATE "C" LIMIT $4"""
# The first page (no cursor) of one direction or both reads only the branches it needs, in the numbering of its own parameters: $1 organisation, $2 collection, $3 types, $4 limit, $5 anchors, $6 both
# (a link of a node to itself is one row, not two; the outbound-only statement has no $6). Most requests are first pages, and a statement of four branches costs more to start than a page costs to read.
_HOP_FIRST_OUT_SQL = """/* pipeshub:graph.get_neighbors_for_nodes_by_relationship_types */ SELECT x.anchor, x.coll, x.key, x.dir, x.rel, x.doc, x.edge_coll, x.ekey FROM (
  SELECT e.from_id AS anchor, 'outbound' AS dir, e.to_coll AS coll, e.to_id AS key, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) AS rel, e.coll AS edge_coll, e.ekey, e.doc
     FROM graph.edges e WHERE e.org_id = $1 AND e.coll IN ('nodeRelations', 'recordLinks') AND e.from_coll = $2 AND e.from_id COLLATE "C" = ANY($5::text[])
       AND coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($3::text[])
     ORDER BY e.from_id COLLATE "C", e.to_coll COLLATE "C", e.to_id COLLATE "C", coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) COLLATE "C", e.coll COLLATE "C", e.ekey COLLATE "C" LIMIT $4
) x ORDER BY x.anchor COLLATE "C", x.coll COLLATE "C", x.key COLLATE "C", x.rel COLLATE "C", x.edge_coll COLLATE "C", x.ekey COLLATE "C" LIMIT $4"""
_HOP_FIRST_IN_SQL = """/* pipeshub:graph.get_neighbors_for_nodes_by_relationship_types */ SELECT x.anchor, x.coll, x.key, x.dir, x.rel, x.doc, x.edge_coll, x.ekey FROM (
  SELECT e.to_id AS anchor, 'inbound' AS dir, e.from_coll AS coll, e.from_id AS key, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) AS rel, e.coll AS edge_coll, e.ekey, e.doc
     FROM graph.edges e WHERE e.org_id = $1 AND e.coll IN ('nodeRelations', 'recordLinks') AND e.to_coll = $2 AND e.to_id COLLATE "C" = ANY($5::text[])
       AND NOT ($6::bool AND e.from_coll = e.to_coll AND e.from_id = e.to_id)
       AND coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($3::text[])
     ORDER BY e.to_id COLLATE "C", e.from_coll COLLATE "C", e.from_id COLLATE "C", coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) COLLATE "C", e.coll COLLATE "C", e.ekey COLLATE "C" LIMIT $4
) x ORDER BY x.anchor COLLATE "C", x.coll COLLATE "C", x.key COLLATE "C", x.rel COLLATE "C", x.edge_coll COLLATE "C", x.ekey COLLATE "C" LIMIT $4"""
_HOP_FIRST_ANY_SQL = """/* pipeshub:graph.get_neighbors_for_nodes_by_relationship_types */ SELECT x.anchor, x.coll, x.key, x.dir, x.rel, x.doc, x.edge_coll, x.ekey FROM (
  (SELECT e.from_id AS anchor, 'outbound' AS dir, e.to_coll AS coll, e.to_id AS key, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) AS rel, e.coll AS edge_coll, e.ekey, e.doc
     FROM graph.edges e WHERE e.org_id = $1 AND e.coll IN ('nodeRelations', 'recordLinks') AND e.from_coll = $2 AND e.from_id COLLATE "C" = ANY($5::text[])
       AND coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($3::text[])
     ORDER BY e.from_id COLLATE "C", e.to_coll COLLATE "C", e.to_id COLLATE "C", coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) COLLATE "C", e.coll COLLATE "C", e.ekey COLLATE "C" LIMIT $4)
  UNION ALL
  (SELECT e.to_id, 'inbound', e.from_coll, e.from_id, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')), e.coll, e.ekey, e.doc
     FROM graph.edges e WHERE e.org_id = $1 AND e.coll IN ('nodeRelations', 'recordLinks') AND e.to_coll = $2 AND e.to_id COLLATE "C" = ANY($5::text[])
       AND NOT ($6::bool AND e.from_coll = e.to_coll AND e.from_id = e.to_id)
       AND coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($3::text[])
     ORDER BY e.to_id COLLATE "C", e.from_coll COLLATE "C", e.from_id COLLATE "C", coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) COLLATE "C", e.coll COLLATE "C", e.ekey COLLATE "C" LIMIT $4)
) x(anchor, dir, coll, key, rel, edge_coll, ekey, doc) ORDER BY x.anchor COLLATE "C", x.dir COLLATE "C", x.coll COLLATE "C", x.key COLLATE "C", x.rel COLLATE "C", x.edge_coll COLLATE "C", x.ekey COLLATE "C" LIMIT $4"""


_NO_AFTER = ("", "", "", "", "")


# The page of a cursor of the old format (no ``v2:`` prefix: a walk that began before the ordered page): the whole key, joined by chr(1) and compared as one string, and cursors of that kind in return, so the
# walk keeps its order to its end. Reads every edge of the anchors per page, so it is for those walks only.
# shortcut: such a walk over a hub pages slowly until it ends; nothing starts one any more.
_HOP_PAGE_WHOLE_KEY_SQL = """/* pipeshub:graph.get_neighbors_for_nodes_by_relationship_types */ SELECT e.anchor, e.coll, e.key, e.dir,
    coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) AS rel, e.doc,
    concat_ws(chr(1), e.anchor, e.dir, e.coll, e.key, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')), e.edge_coll, e.ekey) COLLATE "C" AS page_key FROM (
    SELECT e.from_id AS anchor, e.to_coll AS coll, e.to_id AS key, 'outbound' AS dir, e.ekey, e.doc, e.coll AS edge_coll FROM graph.edges e
      WHERE $7::bool AND e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.from_coll = $3 AND e.from_id = ANY($4::text[])
    UNION ALL
    SELECT e.to_id, e.from_coll, e.from_id, 'inbound', e.ekey, e.doc, e.coll FROM graph.edges e
      WHERE $8::bool AND e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.to_coll = $3 AND e.to_id = ANY($4::text[])
        AND NOT ($9::bool AND e.from_coll = e.to_coll AND e.from_id = e.to_id)) e
    WHERE coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($5::text[])
      AND concat_ws(chr(1), e.anchor, e.dir, e.coll, e.key, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')), e.edge_coll, e.ekey) COLLATE "C" > $10::text
    ORDER BY page_key LIMIT $6"""

# With few statistics, or a cursor whose range the planner cannot size, a scan of the edges (or a bitmap of them) and a sort can look cheaper than the ordered index and a page: both are off for
# the page, and so is a parallel scan (a page is a few rows). The plan is the generic one from the first run (planned once per connection, not on every call; it is as good as a plan for the values,
# see the test of it). The sort left is the incremental one over the index's order (an expression of the document cannot be an index column under row-level security).
# A full sort is off too: PostgreSQL 18 can skip-scan the other direction's index for the anchor (its id is that index's last column), and a generic plan costs every leaf of the
# partitioned table, so statistics that say ids repeat (the partitioned parent's, which autovacuum never refreshes) made that scan of every edge of the anchor and a sort of them win.
# A sort that remains (of the branches' pages, a few pages of rows) still costs ``disable_cost`` on PostgreSQL 17, so JIT is off, or it would compile every page.
# The statement returns the six settings as they were, and a page read in a caller's transaction puts them back (``_HOP_RESTORE``); in a unit of its own they end with it.
_HOP_PROFILE = ("/* pipeshub:graph.hop_page_profile */ SELECT w.b, w.s, w.p, w.m, w.o, w.j, set_config('enable_bitmapscan', 'off', true), set_config('enable_seqscan', 'off', true), "
                "set_config('max_parallel_workers_per_gather', '0', true), set_config('plan_cache_mode', 'force_generic_plan', true), set_config('enable_sort', 'off', true), "
                "set_config('jit', 'off', true) "
                "FROM (SELECT current_setting('enable_bitmapscan') AS b, current_setting('enable_seqscan') AS s, current_setting('max_parallel_workers_per_gather') AS p, "
                "current_setting('plan_cache_mode') AS m, current_setting('enable_sort') AS o, current_setting('jit') AS j OFFSET 0) w")
_HOP_RESTORE = ("/* pipeshub:graph.hop_page_restore */ SELECT set_config('enable_bitmapscan', $1, true), set_config('enable_seqscan', $2, true), "
                "set_config('max_parallel_workers_per_gather', $3, true), set_config('plan_cache_mode', $4, true), set_config('enable_sort', $5, true), set_config('jit', $6, true)")


# A cursor of the paged read is "v2:" and the seven fields of the row's order (anchor, direction, neighbour collection, neighbour id, type, edge collection, edge key), each with "\\" written "\\\\" and the
# separator "\x01" written "\\1", joined by the separator: every id round-trips, and the order is the tuple's throughout. A cursor without the prefix is one a walk began before this format, in the order of the
# whole key as one string: it is served by the statement that compares that string and keeps returning cursors of its own kind, so a walk keeps its one order to its end and ends (the key only grows).
# shortcut: such a walk reads every edge of its anchors per page, as before; it is only a walk started before the upgrade. An anchor id that starts with "v2:" in such a walk would be read as the new format.
V2 = "v2:"


def _cursor(row: Any) -> str:  # noqa: ANN401
    fields = (row["anchor"], row["dir"], row["coll"], row["key"], row["rel"], row["edge_coll"], row["ekey"])
    text = "\x01".join(fields)
    if text.count("\x01") == 6 and "\\" not in text:      # no field holds the separator or the escape (every id of the application): nothing to write out
        return V2 + text
    return V2 + "\x01".join(f.replace("\\", "\\\\").replace("\x01", "\\1") for f in fields)


def _decode_cursor(after: str) -> list[str]:
    parts = after[len(V2):].split("\x01") if after.startswith(V2) else []
    if len(parts) != 7 or parts[1] not in ("inbound", "outbound"):
        raise ValueError("not a cursor of the ordered neighbour page")
    return [re.sub(r"\\(.)", lambda m: "\x01" if m.group(1) == "1" else m.group(1), f) for f in parts]


def _hop_args(org: str, node_collection: str, node_keys: list[str], types: list[str], limit: int, *, out: bool, inn: bool, both: bool, after: str) -> list[Any]:
    """The parameters of ``_HOP_PAGE_SQL`` for the page after cursor ``after`` (empty: the first page). A cursor is what a page returned, so a malformed one is an error."""
    anchors = sorted(set(node_keys))
    if after == "":
        eq_out = eq_in = False
        a, o_after, i_after, gt = "", _NO_AFTER, _NO_AFTER, anchors
    else:
        parts = _decode_cursor(after)
        a, d, *rest = parts
        o_after = tuple(rest) if d == "outbound" else _NO_AFTER       # the anchor's own outbound edges all follow a cursor that is in its inbound edges
        i_after = tuple(rest)
        eq_out, eq_in = a in anchors and d in ("inbound", "outbound"), a in anchors and d == "inbound"      # an anchor's inbound edges all precede a cursor in its outbound edges
        gt = [x for x in anchors if x > a]
    return [org, node_collection, types, limit, out, inn, both, out and eq_out, a, *o_after, gt, inn and eq_in, a, *i_after, gt]


def _hop_statement(org: str, node_collection: str, node_keys: list[str], types: list[str], limit: int, *, out: bool, inn: bool, both: bool, after: str) -> tuple[str, list[Any]]:
    """The statement and parameters of the page after ``after`` (a ``ValueError`` for a cursor that is not of the ordered page)."""
    if after == "":
        anchors = sorted(set(node_keys))
        if out and inn:
            return _HOP_FIRST_ANY_SQL, [org, node_collection, types, limit, anchors, both]
        return (_HOP_FIRST_OUT_SQL, [org, node_collection, types, limit, anchors]) if out else (_HOP_FIRST_IN_SQL, [org, node_collection, types, limit, anchors, both])
    return _HOP_PAGE_SQL, _hop_args(org, node_collection, node_keys, types, limit, out=out, inn=inn, both=both, after=after)


async def _hop_page(tx: Tx, org: str, node_collection: str, node_keys: list[str], types: list[str], limit: int, *, out: bool, inn: bool, both: bool, after: str,
                    restore: bool = False) -> list[dict[str, Any]]:
    """The page after ``after`` with each row's cursor as ``page_key``: a ``v2:`` cursor for a first page or a cursor of that format; a cursor of the old format (pre-upgrade walks only) gets the whole-key statement and cursors of that kind."""
    try:
        sql, args = _hop_statement(org, node_collection, node_keys, types, limit, out=out, inn=inn, both=both, after=after)
    except ValueError:      # a cursor of a walk that began before the ordered page: its own order to its end
        return [dict(r) for r in await tx.fetch(_HOP_PAGE_WHOLE_KEY_SQL, org, _LINK_COLLS, node_collection, node_keys, types, limit, out, inn, both, after)]
    was = await tx.fetchrow(_HOP_PROFILE)
    # Each statement is named at its call, so the statement checks can read it.
    if sql is _HOP_FIRST_ANY_SQL:
        recs = await tx.fetch(_HOP_FIRST_ANY_SQL, *args)
    elif sql is _HOP_FIRST_OUT_SQL:
        recs = await tx.fetch(_HOP_FIRST_OUT_SQL, *args)
    elif sql is _HOP_FIRST_IN_SQL:
        recs = await tx.fetch(_HOP_FIRST_IN_SQL, *args)
    else:
        recs = await tx.fetch(_HOP_PAGE_SQL, *args)
    rows = [{**r, "page_key": _cursor(r)} for r in recs]
    if restore:      # the caller's transaction goes on with the settings it had
        await tx.fetchval(_HOP_RESTORE, was["b"], was["s"], was["p"], was["m"], was["o"], was["j"])
    return rows


def _page_whole_ids(pointers: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """The first ``limit`` pointers by virtual record id, and with them every other organisation's pointer of the id the page ends on.
    A walk continues after that id, so a pointer cut off from its id here would never be read."""
    ordered = sorted(pointers, key=lambda p: p["virtualRecordId"])
    page = ordered[:limit]
    if page and len(ordered) > limit:
        page += [p for p in ordered[limit:] if p["virtualRecordId"] == page[-1]["virtualRecordId"]]
    return page


async def _unheld_revisions(query: Callable[..., Awaitable[Any]], org: str, ids: list[str], updated_before_ms: int) -> list[tuple[str, str]]:
    """The ``(v, rev)`` pairs of ``stage_states_unheld_revisions`` for one org: the stage states the vetted read of graph_0010 gives for the ids (in chunks of its bound), grouped
    here with the cut-off, or the statement for a virtual record id out of its bounds or a chunk whose states reached the function's row bound (it may be partial)."""
    if all(0 < len(v) <= 200 for v in ids):
        out: list[tuple[str, str]] = []
        for i in range(0, len(ids), 1000):
            row = await query(lambda tx, c=ids[i:i + 1000]: tx.fetchrow("""/* pipeshub:graph.stage_states_unheld_vetted */ WITH f AS MATERIALIZED (
                    SELECT virtual_record_id AS v, revision AS rev, updated_at_ms FROM graph.stage_states_unheld($1::text[])),
                  g AS (SELECT v, rev FROM f GROUP BY 1, 2 HAVING max(coalesce(updated_at_ms::numeric, 0)) < $2::bigint)
                SELECT (SELECT count(*) FROM f) AS read, array_agg(g.v ORDER BY g.v, g.rev) AS vs, array_agg(g.rev ORDER BY g.v, g.rev) AS revs FROM g""", c, updated_before_ms), None)
            if row["read"] >= VETTED_BOUND:
                break
            out += list(zip(row["vs"] or [], row["revs"] or [], strict=True))
        else:
            return out
    rows = await query(lambda tx: tx.fetch("""/* pipeshub:graph.stage_states_unheld_revisions */ WITH g AS (SELECT s.doc->>'virtualRecordId' AS v, s.doc->>'rev' AS rev,
            max(coalesce((s.doc->>'updatedAtMs')::numeric, 0)) AS newest FROM graph.nodes s WHERE s.org_id = $1 AND s.coll = $2
            AND s.doc->>'virtualRecordId' = ANY($3::text[]) AND s.doc->>'rev' IS NOT NULL GROUP BY 1, 2)
        SELECT g.v, g.rev FROM g WHERE g.newest < $4::bigint AND NOT EXISTS (SELECT 1 FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records' AND r.doc->>'virtualRecordId' = g.v AND (r.doc->>'contentRev' = g.rev OR (r.doc->>'hasIndexedCopy' = 'true' AND r.doc->>'indexingStatus' IS NOT NULL AND r.doc->>'indexingStatus' <> 'COMPLETED' AND coalesce(r.doc->>'isPlaceholder', 'false') <> 'true'))) ORDER BY g.v, g.rev""",
                                              org, _STAGES, ids, updated_before_ms), None)
    return [(r["v"], r["rev"]) for r in rows]


# The next page of an org's code files lacking ``connectorId``, past a key: the column's own collation for the compare and the order, so the primary key
# (org_id, coll, id) serves both as an index scan (a test reads its plan).
CODE_FILE_SCOPE_PAGE_SQL = """/* pipeshub:graph.code_file_scope_page */ SELECT id FROM graph.nodes
    WHERE org_id = $1 AND coll = 'codeFiles' AND NOT (doc ? 'connectorId') AND id > $2 ORDER BY id LIMIT $3"""


# The fill of one page: the code files of the page's ids, by the primary key, and their records by the same ids.
CODE_FILE_SCOPE_FILL_SQL = """/* pipeshub:graph.backfill_code_file_scope_page */ WITH u AS (UPDATE graph.nodes c
    SET doc = c.doc || jsonb_build_object('connectorId', r.doc->'connectorId', 'recordGroupId', r.doc->'recordGroupId')
    FROM graph.nodes r WHERE c.org_id = $1 AND c.coll = 'codeFiles' AND c.id = ANY($2::text[]) AND r.org_id = $1 AND r.coll = 'records' AND r.id = c.id
      AND NOT (c.doc ? 'connectorId') AND r.doc->>'connectorId' IS NOT NULL
    RETURNING 1) SELECT count(*) FROM u"""


# Statements are literals (the runtime's SQL lint): the guarded twin of the record-scoped block delete repeats it with
# ``NOT EXISTS`` a record with the id, in any state. One DELETE of edges: an edge with both ends in b (blocks of one file, a
# self-loop) must not be the target of two sub-statements.
DELETE_BLOCKS_FOR_RECORDS_SQL = """/* pipeshub:graph.delete_blocks_for_records */ WITH b AS (
  SELECT id FROM graph.nodes n0 WHERE n0.org_id = $1 AND coll = 'blocks' AND doc->>'recordId' = ANY($2::text[])),
  de AS (DELETE FROM graph.edges e WHERE e.org_id = $1 AND ((e.from_coll = 'blocks' AND e.from_id IN (SELECT id FROM b))
         OR (e.to_coll = 'blocks' AND e.to_id IN (SELECT id FROM b))) RETURNING 1),
  d AS (DELETE FROM graph.nodes n USING b WHERE n.org_id = $1 AND n.coll = 'blocks' AND n.id = b.id RETURNING 1)
  SELECT count(*) FROM d"""
DELETE_BLOCKS_OF_GONE_RECORDS_SQL = """/* pipeshub:graph.delete_blocks_for_records */ WITH b AS (
  SELECT id FROM graph.nodes n0 WHERE n0.org_id = $1 AND coll = 'blocks' AND doc->>'recordId' = ANY($2::text[])
    AND NOT EXISTS (SELECT 1 FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = n0.doc->>'recordId')),
  de AS (DELETE FROM graph.edges e WHERE e.org_id = $1 AND ((e.from_coll = 'blocks' AND e.from_id IN (SELECT id FROM b))
         OR (e.to_coll = 'blocks' AND e.to_id IN (SELECT id FROM b))) RETURNING 1),
  d AS (DELETE FROM graph.nodes n USING b WHERE n.org_id = $1 AND n.coll = 'blocks' AND n.id = b.id RETURNING 1)
  SELECT count(*) FROM d"""
# The orphan sweep: one page of blocks by the primary key (the recordId index is hash-ordered), and the orphans among them
# counted or deleted with the record checked again and the age floor.
ORPHAN_BLOCKS_PAGE_SQL = """/* pipeshub:graph.orphan_blocks_page */ SELECT id, doc->>'recordId' AS rid
  FROM graph.nodes WHERE org_id = $1 AND coll = 'blocks' AND id > $2 ORDER BY id LIMIT $3"""
ORPHAN_BLOCKS_RECORDS_SQL = """/* pipeshub:graph.orphan_blocks_records */ SELECT id FROM graph.nodes
  WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[])"""
ORPHAN_BLOCKS_COUNT_SQL = """/* pipeshub:graph.orphan_blocks_count */ SELECT count(*) FROM (
  SELECT id FROM graph.nodes n0 WHERE n0.org_id = $1 AND coll = 'blocks' AND id = ANY($2::text[])
    AND doc->>'recordId' = ANY($3::text[]) AND coalesce((doc->>'updatedAtTimestamp')::bigint, 0) < $4
    AND NOT EXISTS (SELECT 1 FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = n0.doc->>'recordId')) s"""
# Run first in the delete's unit: under READ COMMITTED the DELETE alone re-checks only the row it locks, not the age its CTE read, so a
# block refreshed while it waited would go. Locked, the next statement reads the committed row.
ORPHAN_BLOCKS_LOCK_SQL = """/* pipeshub:graph.orphan_blocks_lock */ SELECT id FROM graph.nodes
  WHERE org_id = $1 AND coll = 'blocks' AND id = ANY($2::text[]) ORDER BY id FOR UPDATE"""
ORPHAN_BLOCKS_DELETE_SQL = """/* pipeshub:graph.delete_orphan_blocks */ WITH b AS (
  SELECT id FROM graph.nodes n0 WHERE n0.org_id = $1 AND coll = 'blocks' AND id = ANY($2::text[])
    AND doc->>'recordId' = ANY($3::text[]) AND coalesce((doc->>'updatedAtTimestamp')::bigint, 0) < $4
    AND NOT EXISTS (SELECT 1 FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = n0.doc->>'recordId')),
  de AS (DELETE FROM graph.edges e WHERE e.org_id = $1 AND ((e.from_coll = 'blocks' AND e.from_id IN (SELECT id FROM b))
         OR (e.to_coll = 'blocks' AND e.to_id IN (SELECT id FROM b))) RETURNING 1),
  d AS (DELETE FROM graph.nodes n USING b WHERE n.org_id = $1 AND n.coll = 'blocks' AND n.id = b.id RETURNING 1)
  SELECT count(*) FROM d"""


class CodeGraphMixin(PgBase):
    async def _sweep_orgs(self) -> list[str | None]:
        """``[None]`` under an org context (the ambient org); under a system context (the indexing tick's sweeps) every organisation, through the
        vetted ``graph.system_orgs`` (no jobs login needed). No context at all raises."""
        if current_or_system().kind != "system":
            return [None]
        orgs: set[str] = set()
        after, after_id = "", ""
        while True:      # active or not, in pages of 1,000; an extracted (external) organization is a node in its org's partition, not an org
            rows = await self._system_read(lambda tx, a=after, i=after_id: tx.fetch(
                "/* pipeshub:graph.system_orgs */ SELECT org_id, node_id FROM graph.system_orgs($1, $2, $3, $4, 1000)", True, False, a, i))
            orgs.update(r[0] for r in rows)
            if len(rows) < 1000:
                break
            after, after_id = rows[-1][0], rows[-1][1]
        return sorted(orgs)

    @contextmanager
    def _sweep(self, org: str | None, errors: list[tuple[str, Exception]]) -> Iterator[None]:
        """One organisation's part of a sweep, bound to that org. A failure of one of several organisations is logged with its id and kept in
        ``errors`` so the later organisations still run; ``_raise_failed`` raises it after the loop, so it is never silent."""
        if org is None:
            yield
            return
        try:
            with org_context.for_org(org, job="graph.sweep"):
                yield
        except Exception as e:
            # A per-org line, not the handling one: _raise_failed raises the first failure after the loop, and its handler
            # logs it once (log_failure here would mark it logged and demote that line).
            log_event(self.logger, "graph.provider.step_failed", level=logging.WARNING, op="_sweep", step="org_sweep",
                      target_org_id=org, outcome="failure", error_class=error_class.classify_error(e), error_type=type(e).__name__)
            errors.append((org, e))

    @staticmethod
    def _raise_failed(errors: list[tuple[str, Exception]]) -> None:
        if errors:
            first = errors[0][1]
            first.add_note(f"{len(errors)} organisation(s) failed in this pass: {sorted(o for o, _ in errors)}")
            raise first

    async def get_nodes_by_field_prefix(self, collection: str, field_name: str, prefix: str, filters: dict[str, Any] | None = None, limit: int = 400,
                                        transaction: str | None = None, *, raise_on_error: bool = False, return_fields: list[str] | None = None) -> list[dict]:
        org = current_org_id()
        keys, vals, ins = _filters(filters)
        scope = _prefix_scope(collection, field_name, prefix, filters, org, limit)
        try:
            if scope is not None:
                # graph_0060: a prefix within the connector (and record group), by its index; under row-level security a plain statement cannot seek it.
                rows = await self._q(lambda tx: tx.fetch(
                    "/* pipeshub:graph.code_files_by_prefix */ SELECT node_id, doc FROM graph.code_files_by_prefix($1, $2, $3, $4)", *scope, prefix, limit), transaction)
            elif (collection, field_name) == ("codeFiles", "filePath"):      # the indexed form: the range the text_pattern_ops index serves
                rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_nodes_by_field_prefix_path */ SELECT n.doc FROM graph.nodes n
                    WHERE n.org_id = $1 AND n.coll = $2 AND $3::text IS NOT NULL AND n.doc->>'filePath' ~>=~ $4::text AND n.doc->>'filePath' ~<~ ($4::text || chr(1114111))
                    AND NOT EXISTS (SELECT 1 FROM unnest($6::text[], $7::text[]) f(k, v) WHERE CASE WHEN f.v = 'null' THEN coalesce(n.doc->f.k, 'null'::jsonb) <> 'null'::jsonb ELSE n.doc->f.k IS DISTINCT FROM f.v::jsonb END)
                AND NOT EXISTS (SELECT 1 FROM jsonb_each($8::jsonb) f WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(f.value) x WHERE x = n.doc->f.key)) LIMIT $5""", org, collection, _field(field_name), prefix, limit, keys, vals, ins), transaction)
            else:
                rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_nodes_by_field_prefix */ SELECT n.doc FROM graph.nodes n
                    WHERE n.org_id = $1 AND n.coll = $2 AND n.doc->>$3 ~>=~ $4::text AND n.doc->>$3 ~<~ ($4::text || chr(1114111))
                    AND NOT EXISTS (SELECT 1 FROM unnest($6::text[], $7::text[]) f(k, v) WHERE CASE WHEN f.v = 'null' THEN coalesce(n.doc->f.k, 'null'::jsonb) <> 'null'::jsonb ELSE n.doc->f.k IS DISTINCT FROM f.v::jsonb END)
                AND NOT EXISTS (SELECT 1 FROM jsonb_each($8::jsonb) f WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(f.value) x WHERE x = n.doc->f.key)) LIMIT $5""", org, collection, _field(field_name), prefix, limit, keys, vals, ins), transaction)
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_nodes_by_field_prefix")
            return []
        docs = [_doc(r["doc"]) for r in rows]
        if return_fields is not None:      # only these fields; _key, _id and id all name the stored id, and _id gains its collection
            return [{f: (f"{collection}/{d['id']}" if f == "_id" else d.get("id" if f in ("_key", "id") else f)) for f in return_fields} for d in docs]
        return [_arango(_doc(r["doc"]), collection) for r in rows]

    async def search_nodes_by_field_terms(self, collection: str, field_name: str, terms: list[str], filters: dict[str, Any] | None = None,
                                          limit: int = 400, transaction: str | None = None, *, raise_on_error: bool = False) -> list[dict]:
        org = current_org_id()
        if not terms:
            return []
        keys, vals, ins = _filters(filters)
        pats = [f"%{_like(t.lower())}%" for t in terms]
        try:
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.search_nodes_by_field_terms */ SELECT n.doc FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = $2 AND lower(n.doc->>$3) LIKE ANY($4::text[])
                AND NOT EXISTS (SELECT 1 FROM unnest($6::text[], $7::text[]) f(k, v) WHERE n.doc->f.k IS DISTINCT FROM f.v::jsonb)
                AND NOT EXISTS (SELECT 1 FROM jsonb_each($8::jsonb) f WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(f.value) x WHERE x = n.doc->f.key)) LIMIT $5""", org, collection, _field(field_name), pats, limit, keys, vals, ins), transaction)
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="search_nodes_by_field_terms")
            return []
        return [_arango(_doc(r["doc"]), collection) for r in rows]

    async def count_nodes_by_filters(self, collection: str, filters: dict[str, Any] | None = None, in_filters: dict[str, list[Any]] | None = None,
                                     transaction: str | None = None) -> int:
        org = current_org_id()
        if (group := _records_by_group(collection, filters, in_filters)) is not None:
            # The one count a connector sync owes: by group and status, from the vetted function that reads the partial index (a plain statement under row-level
            # security cannot use it). The same rows as the statement below counts.
            return int(await self._q(lambda tx: tx.fetchval(
                "/* pipeshub:graph.records_count_by_group */ SELECT graph.records_count_by_group($1, $2, $3)", *group), transaction) or 0)
        keys, vals, ins = _filters(filters, in_filters)
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.count_nodes_by_filters */ SELECT count(*) FROM graph.nodes n
            WHERE n.org_id = $1 AND n.coll = $2
            AND NOT EXISTS (SELECT 1 FROM unnest($3::text[], $4::text[]) f(k, v) WHERE n.doc->f.k IS DISTINCT FROM f.v::jsonb)
                AND NOT EXISTS (SELECT 1 FROM jsonb_each($5::jsonb) f WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(f.value) x WHERE x = n.doc->f.key))""", org, collection, keys, vals, ins), transaction) or 0)

    async def has_nodes_by_filters(self, collection: str, filters: dict[str, Any] | None = None, in_filters: dict[str, list[Any]] | None = None,
                                   transaction: str | None = None) -> bool:
        org = current_org_id()
        if (group := _records_by_group(collection, filters, in_filters)) is not None:
            # Whether a repository is still indexing, asked by every code-graph answer and once per finished file: the generic statement below reads every
            # record of the org when none matches, a count the group's whole backlog. The function stops at the first index entry.
            return bool(await self._q(lambda tx: tx.fetchval(
                "/* pipeshub:graph.records_exist_by_group */ SELECT graph.records_exist_by_group($1, $2, $3)", *group), transaction))
        keys, vals, ins = _filters(filters, in_filters)
        return bool(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.has_nodes_by_filters */ SELECT EXISTS (SELECT 1 FROM graph.nodes n
            WHERE n.org_id = $1 AND n.coll = $2
            AND NOT EXISTS (SELECT 1 FROM unnest($3::text[], $4::text[]) f(k, v) WHERE n.doc->f.k IS DISTINCT FROM f.v::jsonb)
                AND NOT EXISTS (SELECT 1 FROM jsonb_each($5::jsonb) f WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(f.value) x WHERE x = n.doc->f.key)))""", org, collection, keys, vals, ins), transaction))

    async def get_nodes_updated_since(self, collection: str, timestamp_field: str, since: int, filters: dict[str, Any] | None = None,
                                      return_fields: list[str] | None = None, transaction: str | None = None, *, raise_on_error: bool = False) -> list[dict]:
        org = current_org_id()
        keys, vals, ins = _filters(filters)
        group = _records_by_group(collection, filters, None)
        try:
            if group is not None and group[2] is not None and transaction is None:
                docs = await self._records_of_repository("""/* pipeshub:graph.get_nodes_updated_since_in_group */ SELECT p.node_id AS id,
                      CASE WHEN p.doc->$4 > to_jsonb($5::bigint) AND p.doc->>'orgId' = $6 THEN p.doc END AS kept
                    FROM graph.records_page_by_group($1, $2, $3) p ORDER BY p.node_id""", group[0], _field(timestamp_field), since, group[2])
                if docs is not None:
                    found = [_arango(_doc(doc), collection) for doc in docs]
                    return [{f: d.get(f) for f in return_fields} for d in found] if return_fields else found
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_nodes_updated_since */ SELECT n.doc FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = $2 AND n.doc->$3 > to_jsonb($4::bigint)
                AND NOT EXISTS (SELECT 1 FROM unnest($5::text[], $6::text[]) f(k, v) WHERE n.doc->f.k IS DISTINCT FROM f.v::jsonb)
                AND NOT EXISTS (SELECT 1 FROM jsonb_each($7::jsonb) f WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(f.value) x WHERE x = n.doc->f.key))""", org, collection, _field(timestamp_field), since, keys, vals, ins), transaction)
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_nodes_updated_since")
            return []
        docs = [_arango(_doc(r["doc"]), collection) for r in rows]
        return [{f: d.get("_key" if f == "_key" else f) for f in return_fields} for d in docs] if return_fields else docs

    async def ensure_nodes(self, nodes: list[dict[str, Any]], collection: str, transaction: str | None = None) -> None:
        org = current_org_id()
        if not nodes:
            return
        docs = []
        for n in nodes:
            if "id" not in n and "_key" not in n:
                raise ValueError("ensure_nodes requires every node to carry an id")
            d = {k: v for k, v in n.items() if k not in ("_key", "_id")}
            d["id"] = n.get("id") or n["_key"]
            self._validator.validate_node(collection, d)
            docs.append({"id": d["id"], "doc": d})
        await self._q(lambda tx: tx.execute("""/* pipeshub:graph.ensure_nodes */ INSERT INTO graph.nodes (org_id, coll, id, doc)
            SELECT $1, $2, x.id, (SELECT coalesce(jsonb_object_agg(_nv.key, _nv.value), '{}'::jsonb) FROM jsonb_each(x.doc) AS _nv WHERE _nv.value <> 'null'::jsonb) FROM jsonb_to_recordset($3::jsonb) AS x(id text, doc jsonb)
            ON CONFLICT (org_id, coll, id) DO NOTHING""", org, collection, _j(docs)), transaction, write=True)

    async def ensure_pipeline_schema(self) -> None:
        return None  # the (org, coll, id) primary key is the stage state's unique key

    async def update_sync_point_if(self, sync_point_key: str, expected: dict[str, Any], sync_point_data: dict, collection: str) -> bool:
        org = current_org_id()
        from app.utils.time_conversion import get_epoch_timestamp_in_ms
        data = {**sync_point_data, "syncPointKey": sync_point_key, "updatedAtTimestamp": get_epoch_timestamp_in_ms()}

        async def go(tx: Tx) -> int:
            # The row lock first, in a statement of its own (as update_node_fields_if_match): the expectation is an anti-join, which a writer that
            # waited for the lock does not re-check against the row it then updates, so several writers from one revision would all apply.
            point = await tx.fetchval("""/* pipeshub:graph.lock_sync_point */ SELECT id FROM graph.nodes
                WHERE org_id = $1 AND coll = $2 AND doc->>'syncPointKey' = $3 ORDER BY id LIMIT 1 FOR UPDATE""", org, collection, sync_point_key)
            if point is None:
                return 0
            return await tx.fetchval("""/* pipeshub:graph.update_sync_point_if */ WITH u AS (UPDATE graph.nodes n SET doc = (SELECT coalesce(jsonb_object_agg(_nv.key, _nv.value), '{}'::jsonb) FROM jsonb_each(n.doc || $4::jsonb) AS _nv WHERE _nv.value <> 'null'::jsonb)
                WHERE n.org_id = $1 AND n.coll = $2 AND n.id = $3
                  AND NOT EXISTS (SELECT 1 FROM jsonb_each($5::jsonb) f WHERE n.doc->f.key IS DISTINCT FROM f.value
                      AND NOT (f.value = 'null'::jsonb AND n.doc->f.key IS NULL)) RETURNING 1) SELECT count(*) FROM u""",
                                     org, collection, point, _j(data), _j(expected))
        return bool(await self._q(go, None, write=True))

    async def create_sync_point_if_absent(self, sync_point_key: str, sync_point_data: dict, collection: str) -> bool:
        org, now = current_org_id(), get_epoch_timestamp_in_ms()
        data = {k: v for k, v in sync_point_data.items() if v is not None and k not in ("_key", "_id", "id")}
        data.update(syncPointKey=sync_point_key, updatedAtTimestamp=now)
        # The key is the row's primary key, so two first claims meet on one index entry: the later one waits for the earlier to commit, then does nothing.
        n = await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.create_sync_point_if_absent */ WITH i AS (INSERT INTO graph.nodes (org_id, coll, id, doc)
            SELECT $1, $2, $3, $4::jsonb || jsonb_build_object('id', $3::text, 'createdAtTimestamp', $5::bigint)
            WHERE NOT EXISTS (SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND doc->>'syncPointKey' = $3)
            ON CONFLICT (org_id, coll, id) DO NOTHING RETURNING 1) SELECT count(*) FROM i""", org, collection, sync_point_key, _j(data), now), None, write=True)
        return bool(n)

    # ---- code links ----------------------------------------------------------------------------------------------
    async def batch_upsert_node_relations(
        self, edges: list[dict], transaction: str | None = None, *, count_created: bool = False, keep_newer: bool = False
    ) -> bool | int:
        if count_created:  # this store does not report which edges a write created; the store's before/after comparison covers it
            raise NotImplementedError("batch_upsert_node_relations(count_created=True) is not supported on the PostgreSQL graph store")
        org = current_org_id()
        if not edges:
            return True
        groups: dict[tuple, list[dict]] = {}
        for e in edges:
            fk = e.get("from_id") or e.get("_from", "").split("/")[-1]
            tk = e.get("to_id") or e.get("_to", "").split("/")[-1]
            fc = e.get("from_collection") or (e["_from"].split("/")[0] if "/" in e.get("_from", "") else "")
            tc = e.get("to_collection") or (e["_to"].split("/")[0] if "/" in e.get("_to", "") else "")
            props = {k: v for k, v in e.items() if k not in ("from_id", "to_id", "from_collection", "to_collection", "_from", "_to")}
            self._validator.validate_edge(_LINKS, props)
            key = _ekey(_LINKS, props)       # the type, and the constraint name where there is one: two foreign keys of one type between one pair are two edges
            same = groups.setdefault((fk, tk, key), [])
            # The same edge named once with its collections and once without is one edge; repeats apply in order, a null clears the property (``r += props``).
            twin = next((r for r in same if _same_end(r["fc"], fc) and _same_end(r["tc"], tc)), None)
            if twin:
                twin.update(fc=twin["fc"] or fc, tc=twin["tc"] or tc, doc={**twin["doc"], **props})
            else:
                same.append({"fc": fc, "fi": fk, "tc": tc, "ti": tk, "k": key, "doc": props})
        rows = [r for g in groups.values() for r in g]
        # An edge whose end does not exist is skipped, as the MATCH of the Neo4j form does; an end without a collection is a record or a block.
        await self._q(lambda tx: tx.execute("""/* pipeshub:graph.batch_upsert_node_relations */ WITH src AS (SELECT f.coll AS fcoll, x.fi, t.coll AS tcoll, x.ti, x.k, x.doc
              FROM jsonb_to_recordset($3::jsonb) AS x(fc text, fi text, tc text, ti text, k text, doc jsonb)
              CROSS JOIN LATERAL (SELECT f0.coll FROM unnest(CASE WHEN x.fc = '' THEN $4::text[] ELSE ARRAY[x.fc] END) WITH ORDINALITY c(coll, o)
                  JOIN graph.nodes f0 ON f0.org_id = $1 AND f0.coll = c.coll AND f0.id = x.fi ORDER BY c.o LIMIT 1) f
              CROSS JOIN LATERAL (SELECT t0.coll FROM unnest(CASE WHEN x.tc = '' THEN $4::text[] ELSE ARRAY[x.tc] END) WITH ORDINALITY c(coll, o)
                  JOIN graph.nodes t0 ON t0.org_id = $1 AND t0.coll = c.coll AND t0.id = x.ti ORDER BY c.o LIMIT 1) t)
            INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT $1, $2, fcoll, fi, tcoll, ti, k, (SELECT coalesce(jsonb_object_agg(_nv.key, _nv.value), '{}'::jsonb) FROM jsonb_each(doc) AS _nv WHERE _nv.value <> 'null'::jsonb) FROM src
            ON CONFLICT (org_id, coll, from_coll, from_id, to_coll, to_id, ekey) DO UPDATE SET doc = (SELECT coalesce(jsonb_object_agg(_nv.key, _nv.value), '{}'::jsonb) FROM jsonb_each(graph.edges.doc || (
                SELECT s.doc - 'createdAtTimestamp' FROM src s WHERE s.fcoll = graph.edges.from_coll AND s.fi = graph.edges.from_id
                AND s.tcoll = graph.edges.to_coll AND s.ti = graph.edges.to_id AND s.k = graph.edges.ekey)) AS _nv WHERE _nv.value <> 'null'::jsonb)
              WHERE NOT $5::bool OR coalesce((graph.edges.doc->>'buildGeneration')::numeric, 0) <= coalesce((excluded.doc->>'buildGeneration')::numeric, 0)""",
                                                  org, _LINKS, _j(rows), list(_LINK_ENDS), keep_newer), transaction, write=True)
        return True

    async def get_neighbors_by_relationship_types(self, node_key: str, node_collection: str, relationship_types: list[str], direction: str,
                                                  limit: int = 25, transaction: str | None = None) -> list[dict[str, Any]]:
        org = current_org_id()
        if not relationship_types:
            return []
        if direction not in ("outbound", "inbound"):
            raise ValueError(f"direction must be 'outbound' or 'inbound', got {direction!r}")
        out = direction == "outbound"
        try:
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_neighbors_by_relationship_types */ SELECT l.coll, l.key, l.rel, l.doc FROM (
                SELECT e.to_coll AS coll, e.to_id AS key, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) AS rel, e.doc FROM graph.edges e
                  WHERE $7::bool AND e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.from_coll = $3 AND e.from_id = $4
                UNION ALL
                SELECT e.from_coll, e.from_id, coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')), e.doc FROM graph.edges e
                  WHERE NOT $7::bool AND e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.to_coll = $3 AND e.to_id = $4) l
                WHERE l.rel = ANY($5::text[]) LIMIT $6""", org, _LINK_COLLS, node_collection, node_key, relationship_types, limit, out), transaction)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_neighbors_by_relationship_types")
            return []
        return [_neighbour(r, r["key"], r["coll"]) for r in rows]

    async def get_neighbors_for_nodes_by_relationship_types(self, node_keys: list[str], node_collection: str, relationship_types: list[str], direction: str,
                                                            limit: int = 5000, transaction: str | None = None, *,
                                                            raise_on_error: bool = False, after: str | None = None) -> list[dict[str, Any]]:
        org = current_org_id()
        if not node_keys or not relationship_types:
            return []
        if direction not in ("outbound", "inbound", "any"):
            raise ValueError(f"direction must be 'outbound', 'inbound' or 'any', got {direction!r}")
        out, inn, both = direction in ("outbound", "any"), direction in ("inbound", "any"), direction == "any"
        paged = after is not None
        try:
            if paged:
                rows = await self._q(lambda tx: _hop_page(tx, org, node_collection, node_keys, relationship_types, limit, out=out, inn=inn, both=both, after=after, restore=transaction is not None), transaction)
            else:
                rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_neighbors_for_nodes_by_relationship_types */ SELECT e.anchor, e.coll, e.key, e.dir,
                    coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) AS rel, e.doc FROM (
                    SELECT e.from_id AS anchor, e.to_coll AS coll, e.to_id AS key, 'outbound' AS dir, e.ekey, e.doc FROM graph.edges e
                      WHERE $7::bool AND e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.from_coll = $3 AND e.from_id = ANY($4::text[])
                    UNION ALL
                    SELECT e.to_id, e.from_coll, e.from_id, 'inbound', e.ekey, e.doc FROM graph.edges e
                      WHERE $8::bool AND e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.to_coll = $3 AND e.to_id = ANY($4::text[])
                        AND NOT ($9::bool AND e.from_coll = e.to_coll AND e.from_id = e.to_id)) e
                    WHERE coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($5::text[]) LIMIT $6""",
                                                          org, _LINK_COLLS, node_collection, node_keys, relationship_types, limit, out, inn, both), transaction)
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_neighbors_for_nodes_by_relationship_types")
            return []
        return [{"anchorKey": r["anchor"], "direction": r["dir"], **_neighbour(r, r["key"], r["coll"]),
                 **({"cursor": r["page_key"]} if paged else {})} for r in rows]

    async def find_blocks_by_external_ref_prefix(self, org_id: str, connector_id: str, prefixes: list[str], limit: int,
                                                 record_group_ids: list[str] | None = None, transaction: str | None = None, *,
                                                 raise_on_error: bool = False, after_key: str | None = None) -> list[dict[str, Any]]:
        org = current_org_id()
        if not prefixes:
            return []
        try:
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.find_blocks_by_external_ref_prefix */ SELECT n.doc FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = $2 AND n.doc->>'orgId' = $3 AND n.doc->>'connectorId' = $4
                AND ($5::text[] IS NULL OR n.doc->>'recordGroupId' = ANY($5::text[]))
                AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(CASE WHEN jsonb_typeof(n.doc->'externalRefs') = 'array'
                    THEN n.doc->'externalRefs' END) r(v), unnest($6::text[]) p(v) WHERE starts_with(r.v, p.v))
                AND ($8::text IS NULL OR n.id > $8::text)
                ORDER BY n.id LIMIT $7""", org, _BLOCKS, org_id, connector_id, record_group_ids, prefixes, limit, after_key), transaction)
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="find_blocks_by_external_ref_prefix")
            return []
        return [_arango(_doc(r["doc"]), _BLOCKS) for r in rows]

    async def get_edges_by_target_keys(self, target_keys: list[str], edge_collection: str, filters: dict[str, Any] | None = None,
                                       return_field: str = "_from", transaction: str | None = None, *, raise_on_error: bool = False) -> list[str]:
        org = current_org_id()
        if not target_keys:
            return []
        if return_field not in ("_from", "_to"):
            raise ValueError("return_field must be '_from' or '_to'")
        ends, ids = _ends(target_keys)
        keys, vals, ins = _filters(filters)
        pcolls, kind = _edge_scope(edge_collection)
        want_from = return_field == "_from"
        try:
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_edges_by_target_keys */ SELECT DISTINCT
                  CASE WHEN $9::bool THEN e.from_coll ELSE e.to_coll END AS coll, CASE WHEN $9::bool THEN e.from_id ELSE e.to_id END AS key
                FROM unnest($3::text[], $4::text[]) t(c, i) JOIN graph.edges e ON e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.to_id = t.i
                AND (t.c = '' OR e.to_coll = t.c) AND ($5::int = 0 OR ($5::int = 1 AND e.ekey = '') OR ($5::int = 2 AND (e.coll = 'recordLinks' OR e.ekey <> '')))
                AND NOT EXISTS (SELECT 1 FROM unnest($6::text[], $7::text[]) f(k, v) WHERE e.doc->f.k IS DISTINCT FROM f.v::jsonb)
                AND NOT EXISTS (SELECT 1 FROM jsonb_each($8::jsonb) f WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(f.value) x WHERE x = e.doc->f.key))""", org, pcolls, ends, ids, kind, keys, vals, ins, want_from), transaction)
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_edges_by_target_keys")
            return []
        return [f"{r['coll']}/{r['key']}" for r in rows]

    async def delete_edges_by_source_keys(self, source_keys: list[str], edge_collection: str, filters: dict[str, Any] | None = None,
                                          transaction: str | None = None, exclude: dict[str, Any] | None = None,
                                          older_than: dict[str, int] | None = None) -> int:
        org = current_org_id()
        if not source_keys:
            return 0
        ends, ids = _ends(source_keys)
        keys, vals, ins = _filters(filters)
        ex_keys = [_field(k) for k in (exclude or {})]
        ex_vals = [_j(v) for v in (exclude or {}).values()]      # a missing property keeps the edge
        if len(older_than or {}) > 1:
            # One bound, written as a test of the row itself: a NOT EXISTS over the bounds is planned as an anti-join that a write which waited on a
            # lock does not read again, so a lapsed owner's pass could remove an edge a newer owner committed while it waited.
            raise ValueError("older_than takes one property")
        old_keys = [_field(k) for k in (older_than or {})]
        old_vals = [int(v) for v in (older_than or {}).values()]
        pcolls, kind = _edge_scope(edge_collection)
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.delete_edges_by_source_keys */ WITH d AS (DELETE FROM graph.edges e
            USING unnest($3::text[], $4::text[]) s(c, i) WHERE e.org_id = $1 AND e.coll = ANY($2::text[]) AND e.from_id = s.i AND (s.c = '' OR e.from_coll = s.c)
            AND ($5::int = 0 OR ($5::int = 1 AND e.ekey = '') OR ($5::int = 2 AND (e.coll = 'recordLinks' OR e.ekey <> '')))
            AND NOT EXISTS (SELECT 1 FROM unnest($6::text[], $7::text[]) f(k, v) WHERE e.doc->f.k IS DISTINCT FROM f.v::jsonb)
                AND NOT EXISTS (SELECT 1 FROM jsonb_each($8::jsonb) f WHERE NOT EXISTS (SELECT 1 FROM jsonb_array_elements(f.value) x WHERE x = e.doc->f.key))
            AND NOT (cardinality($9::text[]) > 0 AND EXISTS (SELECT 1 FROM unnest($9::text[], $10::text[]) x(k, v) WHERE e.doc->x.k = x.v::jsonb))
            AND (cardinality($11::text[]) = 0 OR (e.doc->>($11::text[])[1])::bigint IS NULL OR (e.doc->>($11::text[])[1])::bigint < ($12::bigint[])[1])
            RETURNING 1) SELECT count(*) FROM d""", org, pcolls, ends, ids, kind, keys, vals, ins, ex_keys, ex_vals, old_keys, old_vals), transaction, write=True) or 0)

    async def max_edge_generation(self, edge_collection: str, filters: dict[str, Any], transaction: str | None = None) -> int:
        org = current_org_id()
        keys, vals, _ins = _filters(filters)
        pcolls, kind = _edge_scope(edge_collection)
        group = filters.get("recordGroupId")
        if isinstance(group, str) and group:
            # By the vetted read: row-level security keeps the group's equality (a jsonb field read, not leakproof) out of the index conditions
            # of a statement it binds, so a plain statement could not seek ``edges_by_record_group``.
            return int(await self._q(lambda tx: tx.fetchval(
                """/* pipeshub:graph.edges_max_generation */ SELECT generation FROM graph.edges_max_generation($1::text[], $2, $3, $4::text[], $5::jsonb[])""",
                pcolls, kind, group, keys, vals), transaction) or 0)   # text; none when no edge carries one
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.max_edge_generation */ SELECT coalesce(max((e.doc->>'buildGeneration')::numeric), 0)::bigint
            FROM graph.edges e WHERE e.org_id = $1 AND e.coll = ANY($2::text[])
            AND ($3::int = 0 OR ($3::int = 1 AND e.ekey = '') OR ($3::int = 2 AND (e.coll = 'recordLinks' OR e.ekey <> '')))
            AND NOT EXISTS (SELECT 1 FROM unnest($4::text[], $5::text[]) f(k, v) WHERE e.doc->f.k IS DISTINCT FROM f.v::jsonb)""",
                                                  org, pcolls, kind, keys, vals), transaction) or 0)

    async def delete_edges_touching_nodes(self, node_keys: list[str], node_collection: str, edge_collection: str, transaction: str | None = None) -> int:
        org = current_org_id()
        if not node_keys:
            return 0
        pcolls, kind = _edge_scope(edge_collection)
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.delete_edges_touching_nodes */ WITH d AS (DELETE FROM graph.edges e WHERE e.org_id = $1
            AND e.coll = ANY($2::text[]) AND ((e.from_coll = $3 AND e.from_id = ANY($4::text[])) OR (e.to_coll = $3 AND e.to_id = ANY($4::text[])))
            AND ($5::int = 0 OR ($5::int = 1 AND e.ekey = '') OR ($5::int = 2 AND (e.coll = 'recordLinks' OR e.ekey <> ''))) RETURNING 1) SELECT count(*) FROM d""", org, pcolls, node_collection, node_keys, kind), transaction, write=True) or 0)

    async def get_edge_rollup_by_file_prefix(self, org_id: str, file_path_prefix: str, relationship_types: list[str], direction: str, connector_id: str,
                                             limit: int = 100000, transaction: str | None = None) -> list[dict]:
        org = current_org_id()
        if direction not in ("outbound", "inbound", "any"):
            raise ValueError("direction must be 'outbound', 'inbound', or 'any'")
        out, inn, both = direction in ("outbound", "any"), direction in ("inbound", "any"), direction == "any"
        try:
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_edge_rollup_by_file_prefix */ WITH scoped AS (
                SELECT r.id FROM graph.nodes cf JOIN graph.nodes r ON r.org_id = cf.org_id AND r.coll = 'records' AND r.id = cf.id
                WHERE cf.org_id = $1 AND cf.coll = 'codeFiles' AND cf.doc->>'orgId' = $3 AND cf.doc->>'filePath' ~>=~ $4::text
                  AND cf.doc->>'filePath' ~<~ ($4::text || chr(1114111)) AND r.doc->>'connectorId' = $5),
              b AS (SELECT n.id, n.doc->>'recordId' AS rid FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'blocks'
                  AND n.doc->>'recordId' IN (SELECT id FROM scoped))
              SELECT l.rid AS "srcRecord", coalesce(l.doc->>'relationshipType', nullif(l.ekey, '')) AS rel, l.dir AS dir,
                     coalesce(t.doc->>'recordId', l.oi) AS "dstRecord", count(*) AS n
              FROM (SELECT b.rid, e.to_coll AS oc, e.to_id AS oi, 'outbound' AS dir, e.ekey, e.doc FROM b JOIN graph.edges e ON $8::bool AND e.org_id = $1
                      AND e.coll = ANY($2::text[]) AND e.from_coll = 'blocks' AND e.from_id = b.id
                    UNION ALL
                    SELECT b.rid, e.from_coll, e.from_id, 'inbound', e.ekey, e.doc FROM b JOIN graph.edges e ON $9::bool AND e.org_id = $1
                      AND e.coll = ANY($2::text[]) AND e.to_coll = 'blocks' AND e.to_id = b.id
                      AND NOT ($10::bool AND e.from_coll = e.to_coll AND e.from_id = e.to_id)) l
                LEFT JOIN graph.nodes t ON t.org_id = $1 AND t.coll = l.oc AND t.id = l.oi
              WHERE coalesce(l.doc->>'relationshipType', nullif(l.ekey, '')) = ANY($6::text[])
              GROUP BY 1, 2, 3, 4 LIMIT $7""", org, _LINK_COLLS, org_id, file_path_prefix, connector_id, relationship_types, limit, out, inn, both), transaction)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_edge_rollup_by_file_prefix")
            return []
        return [dict(r) for r in rows]

    async def get_code_file_ids(self, org_id: str, record_group_id: str) -> list[str]:
        rows = await self._records_of_repository("""/* pipeshub:graph.get_code_file_ids */ SELECT p.node_id AS id,
              CASE WHEN p.doc->>'recordType' = $4 AND p.doc->>'orgId' = $5 THEN p.node_id END AS kept
            FROM graph.records_page_by_group($1, $2, $3) p ORDER BY p.node_id""", record_group_id, RecordTypes.CODE_FILE.value, org_id)
        return await super().get_code_file_ids(org_id, record_group_id) if rows is None else rows

    async def _records_of_repository(self, sql: str, record_group_id: str, *args: Any) -> list | None:  # noqa: ANN401
        """The non-null ``kept`` of each row of ``sql``, a statement over ``graph.records_page_by_group($1, $2, $3)`` that also answers the row's
        ``id``: the records of one repository in id order, a page at a time and in one snapshot, read by the index on the group (row-level security
        hides it from a plain statement, which reads every record of the org). None for what the function refuses: a group id it does not take, or a
        page that ends at an id over 200 characters."""
        current_org_id()
        page = 1000

        async def read(tx: Tx) -> list | None:
            kept: list = []
            after = ""
            while True:
                rows = await tx.fetch(sql, record_group_id, after, page, *args)
                kept += [r["kept"] for r in rows if r["kept"] is not None]
                if len(rows) < page:
                    return kept
                after = rows[-1]["id"]
                if len(after) > 200:
                    return None

        return await self._db.run(read, isolation="repeatable_read") if 1 <= len(record_group_id) <= 200 else None

    async def get_file_paths_for_records(self, org_id: str, record_ids: list[str], transaction: str | None = None, *,
                                         raise_on_error: bool = False) -> dict[str, CodeFileInfo]:
        org = current_org_id()
        if not record_ids:
            return {}
        try:
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_file_paths_for_records */ SELECT r.id AS rid, r.doc->>'recordName' AS name, c.doc AS cf
                FROM graph.nodes r LEFT JOIN graph.nodes c ON c.org_id = r.org_id AND c.coll = 'codeFiles' AND c.id = r.id
                WHERE r.org_id = $1 AND r.coll = 'records' AND r.doc->>'orgId' = $2 AND r.id = ANY($3::text[])""",
                                                  org, org_id, record_ids), transaction)
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False,
                                    op="get_file_paths_for_records")
            return {}
        out: dict[str, CodeFileInfo] = {}
        for r in rows:
            cf = _doc(r["cf"]) if r["cf"] else {}
            path = cf.get("filePath") or r["name"]
            if path:
                out[r["rid"]] = CodeFileInfo(file_path=path, referenced_names=tuple(cf.get("referencedNames") or ()),
                                             changed_names=tuple(cf.get("changedNames") or ()), has_code_file=bool(cf),
                                             commit_sha=cf.get("commitSha") or None)
        return out

    _uncounted_chunk: ClassVar[int | None] = None  # a test sets it to cut the list small

    async def _uncounted_chunk_size(self) -> int:
        """Keys of the unreadable-caller list one statement carries: the per-operation memory (``work_mem``) over the measured cost of a key."""
        if self._uncounted_chunk is not None:
            return self._uncounted_chunk
        try:
            work_mem = await self._q(lambda tx: tx.fetchval("SHOW work_mem"), None)
        except Exception as e:
            error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False,
                                    op="_uncounted_chunk_size", step="work_mem")
            work_mem = None
        return chunk_keys(postgres_budget_bytes(work_mem), POSTGRES_BYTES_PER_KEY)

    async def find_uncalled_blocks(self, org_id: str, connector_id: str, record_ids: list[str], kinds: list[str], relations: list[str],
                                   limit: int, after_key: str | None = None, uncounted_caller_records: list[str] | None = None,
                                   transaction: str | None = None, *, raise_on_error: bool = False) -> tuple[list[dict[str, Any]], str | None]:
        org = current_org_id()
        if not record_ids:
            return [], None
        try:
            if not uncounted_caller_records:
                rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.find_uncalled_blocks */ SELECT b.doc FROM graph.nodes b
                    WHERE b.org_id = $1 AND b.coll = 'blocks' AND b.doc->>'orgId' = $2 AND b.doc->>'connectorId' = $3
                      AND b.doc->>'kind' = ANY($4::text[]) AND b.doc->>'recordId' = ANY($5::text[])
                      AND ($6::text IS NULL OR b.id COLLATE "C" > $6::text)
                      AND NOT EXISTS (SELECT 1 FROM graph.edges e
                        WHERE e.org_id = $1 AND e.coll = ANY($7::text[]) AND e.to_coll = 'blocks' AND e.to_id = b.id
                          AND coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($8::text[]))
                    ORDER BY b.id COLLATE "C" LIMIT $9""", org, org_id, connector_id, kinds, record_ids, after_key, _LINK_COLLS, relations, limit), transaction)
                page = [_arango(_doc(r["doc"]), _BLOCKS) for r in rows]
                return page, (page[-1]["_key"] if len(page) == limit else None)

            # The list of callers that do not count is as large as the connector: counted chunk by chunk (common/uncalled_scan.py).
            async def read_candidates(cursor: str | None, n: int) -> list[Candidate]:
                rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.find_uncalled_blocks */ SELECT b.id, b.doc,
                    (SELECT count(*) FROM graph.edges e
                      WHERE e.org_id = $1 AND e.coll = ANY($7::text[]) AND e.to_coll = 'blocks' AND e.to_id = b.id
                        AND coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($8::text[])) AS callers
                    FROM graph.nodes b
                    WHERE b.org_id = $1 AND b.coll = 'blocks' AND b.doc->>'orgId' = $2 AND b.doc->>'connectorId' = $3
                      AND b.doc->>'kind' = ANY($4::text[]) AND b.doc->>'recordId' = ANY($5::text[])
                      AND ($6::text IS NULL OR b.id COLLATE "C" > $6::text)
                    ORDER BY b.id COLLATE "C" LIMIT $9""", org, org_id, connector_id, kinds, record_ids, cursor, _LINK_COLLS, relations, n), transaction)
                return [Candidate(r["id"], _arango(_doc(r["doc"]), _BLOCKS), int(r["callers"])) for r in rows]

            async def count_callers(keys: Sequence[str], chunk: Sequence[str]) -> dict[str, int]:
                # The caller's record: a block's recordId, or the record itself for a link that starts at one.
                rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.find_uncalled_blocks */ SELECT b.id,
                    (SELECT count(*) FROM graph.edges e
                      WHERE e.org_id = $1 AND e.coll = ANY($3::text[]) AND e.to_coll = 'blocks' AND e.to_id = b.id
                        AND coalesce(e.doc->>'relationshipType', nullif(e.ekey, '')) = ANY($4::text[])
                        AND coalesce(CASE WHEN e.from_coll = 'blocks' THEN (SELECT c.doc->>'recordId' FROM graph.nodes c
                              WHERE c.org_id = $1 AND c.coll = 'blocks' AND c.id = e.from_id) ELSE e.from_id END, '') = ANY($5::text[])) AS n
                    FROM graph.nodes b WHERE b.org_id = $1 AND b.coll = 'blocks' AND b.id = ANY($2::text[])""", org, list(keys), _LINK_COLLS, relations, list(chunk)), transaction)
                return {r["id"]: int(r["n"]) for r in rows}

            page = await find_uncalled(
                read_candidates, count_callers, uncounted_caller_records, limit=limit, after=after_key, chunk=await self._uncounted_chunk_size(),
            )
        except Exception as e:
            if raise_on_error:
                raise
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, op="find_uncalled_blocks")
            return [], None
        return page, (page[-1]["_key"] if len(page) == limit else None)

    # ---- blocks --------------------------------------------------------------------------------------------------
    async def delete_blocks_for_records(
        self, record_ids: list[str], transaction: str | None = None, *, only_if_record_gone: bool = False,
        raise_edge_errors: bool = False,  # one statement removes a block and its edges
    ) -> int:
        org = current_org_id()
        if not record_ids:
            return 0
        # Blocks are found by recordId, so this is right before or after the record goes; every edge of a block goes with it (DETACH DELETE).
        sql = DELETE_BLOCKS_OF_GONE_RECORDS_SQL if only_if_record_gone else DELETE_BLOCKS_FOR_RECORDS_SQL
        return int(await self._q(lambda tx: tx.fetchval(sql, org, record_ids), transaction, write=True) or 0)

    async def delete_orphan_blocks(
        self, org_id: str, *, after: Any, limit: int, older_than_ms: int, dry_run: bool,  # noqa: ANN401
    ) -> dict[str, Any]:
        """See ``IGraphDBProvider.delete_orphan_blocks``."""
        org_id = current_org_id()       # refuses a system context, which would read any org's blocks through the jobs role
        after = after if isinstance(after, str) else ""
        page = await self._q(lambda tx: tx.fetch(ORPHAN_BLOCKS_PAGE_SQL, org_id, after, max(1, int(limit))), None)
        if not page:
            return {"examined": 0, "deleted": 0, "records": [], "next": None}
        ids = [r["id"] for r in page if r["rid"]]
        rids = sorted({r["rid"] for r in page if r["rid"]})
        live = await self._q(lambda tx: tx.fetch(ORPHAN_BLOCKS_RECORDS_SQL, org_id, rids), None) if rids else []
        orphans = sorted(set(rids) - {r["id"] for r in live})
        deleted = 0
        if orphans:
            args = (org_id, ids, orphans, older_than_ms)
            if dry_run:
                deleted = int(await self._q(lambda tx: tx.fetchval(ORPHAN_BLOCKS_COUNT_SQL, *args), None) or 0)
            else:
                async def run(tx: Any) -> int:  # noqa: ANN401
                    await tx.fetch(ORPHAN_BLOCKS_LOCK_SQL, org_id, ids)
                    return await tx.fetchval(ORPHAN_BLOCKS_DELETE_SQL, *args)

                deleted = int(await self._q(run, None, write=True) or 0)
        return {"examined": len(page), "deleted": deleted, "records": orphans, "next": page[-1]["id"] if len(page) >= limit else None}

    async def backfill_block_name_folded(self, limit: int = 5000) -> int:
        current_or_system()
        done = 0
        errors: list[tuple[str, Exception]] = []
        for org_id in await self._sweep_orgs():     # ``limit`` bounds the whole pass, as one query does on Neo4j
            if done >= limit:
                break
            with self._sweep(org_id, errors):
                org = current_org_id()
                done += int(await self._q(lambda tx, org=org, n=limit - done: tx.fetchval("""/* pipeshub:graph.backfill_block_name_folded */ WITH u AS (UPDATE graph.nodes n
                SET doc = n.doc || jsonb_build_object('nameFolded', lower(n.doc->>'name')) WHERE n.org_id = $1 AND n.coll = 'blocks' AND n.id IN (
                    SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'blocks' AND doc->>'nameFolded' IS NULL AND doc->>'name' IS NOT NULL LIMIT $2)
                RETURNING 1) SELECT count(*) FROM u""", org, n), None, write=True) or 0)
        self._raise_failed(errors)
        return done

    async def _code_scope_orgs(self, org_id: str | None) -> list[str | None]:
        """``org_id`` alone (under an org context it must be the bound org), else every org the sweep reaches."""
        if org_id is None:
            return await self._sweep_orgs()
        if current_or_system().kind == "system":
            return [org_id]
        if current_org_id() != org_id:
            raise ValueError("org_id is not the bound org")
        return [None]

    @org_optional
    async def backfill_code_path_scope(self, limit: int = 5000, *, org_id: str | None = None, cursor: ScopeCursor | None = None) -> int:
        current_or_system()
        done = 0
        errors: list[tuple[str, Exception]] = []
        if cursor is not None and not cursor.exhausted:
            done = await self._backfill_code_file_scope_page(limit, org_id, cursor)
            if not cursor.exhausted:
                return done          # the code files are all walked in the call that finds none left: the record groups follow in it
        for sweep_org in await self._code_scope_orgs(org_id):     # ``limit`` bounds the whole pass, as backfill_block_name_folded's
            if done >= limit:
                break
            with self._sweep(sweep_org, errors):
                org = current_org_id()
                done += 0 if cursor is not None else int(await self._q(lambda tx, org=org, n=limit - done: tx.fetchval("""/* pipeshub:graph.backfill_code_file_scope */ WITH u AS (UPDATE graph.nodes c
                SET doc = c.doc || jsonb_build_object('connectorId', r.doc->'connectorId', 'recordGroupId', r.doc->'recordGroupId')
                FROM graph.nodes r WHERE c.org_id = $1 AND c.coll = 'codeFiles' AND r.org_id = $1 AND r.coll = 'records' AND r.id = c.id AND NOT (c.doc ? 'connectorId')
                  AND c.id IN (SELECT f.id FROM graph.nodes f JOIN graph.nodes x ON x.org_id = f.org_id AND x.coll = 'records' AND x.id = f.id
                    WHERE f.org_id = $1 AND f.coll = 'codeFiles' AND NOT (f.doc ? 'connectorId') AND x.doc->>'connectorId' IS NOT NULL LIMIT $2)
                RETURNING 1) SELECT count(*) FROM u""", org, n), None, write=True) or 0)
                if done >= limit:
                    break
                groups = await self._q(lambda tx, org=org, n=limit - done: tx.fetch("""/* pipeshub:graph.backfill_group_repo_key_page */ SELECT id, doc->>'groupName' AS name
                    FROM graph.nodes WHERE org_id = $1 AND coll = 'recordGroups' AND NOT (doc ? 'repoKey') AND doc->>'groupName' IS NOT NULL LIMIT $2""", org, n), None)
                if groups:
                    ids, names = [g["id"] for g in groups], [g["name"] for g in groups]
                    # The name is read again in the update: a rename since the page keeps the key its writer gave it.
                    done += int(await self._q(lambda tx, org=org, ids=ids, names=names: tx.fetchval("""/* pipeshub:graph.backfill_group_repo_key */ WITH u AS (UPDATE graph.nodes g
                        SET doc = g.doc || jsonb_build_object('repoKey', k.key) FROM unnest($2::text[], $3::text[], $4::text[]) k(id, name, key)
                        WHERE g.org_id = $1 AND g.coll = 'recordGroups' AND g.id = k.id AND g.doc->>'groupName' = k.name AND NOT (g.doc ? 'repoKey')
                        RETURNING 1) SELECT count(*) FROM u""", org, ids, names, [repo_key(n) for n in names]), None, write=True) or 0)
        self._raise_failed(errors)
        return done

    async def _backfill_code_file_scope_page(self, limit: int, org_id: str | None, cursor: ScopeCursor) -> int:
        """The next ``limit`` code files lacking ``connectorId`` by (org, id), from ``cursor.org``/``cursor.after`` on, across orgs."""
        errors: list[tuple[str, Exception]] = []
        left, updated = limit, 0
        for sweep_org in sorted(await self._code_scope_orgs(org_id), key=lambda o: o or ""):
            if left <= 0:
                break
            with self._sweep(sweep_org, errors):
                org = current_org_id()
                if cursor.org is not None and org < cursor.org:
                    continue
                after = cursor.after if cursor.org == org else ""
                ids = [r["id"] for r in await self._q(lambda tx, org=org, after=after, n=left: tx.fetch(CODE_FILE_SCOPE_PAGE_SQL, org, after, n), None)]
                if not ids:
                    continue
                cursor.org, cursor.after = org, ids[-1]
                left -= len(ids)
                updated += int(await self._q(lambda tx, org=org, ids=ids: tx.fetchval(CODE_FILE_SCOPE_FILL_SQL, org, ids), None, write=True) or 0)
        self._raise_failed(errors)
        if left == limit:          # no org had a row past the cursor
            cursor.exhausted = True
        return updated

    @org_optional
    async def code_path_scope_pending(self, *, org_id: str | None = None) -> bool:
        current_or_system()
        errors: list[tuple[str, Exception]] = []
        pending = False
        for sweep_org in await self._code_scope_orgs(org_id):
            with self._sweep(sweep_org, errors):
                org = current_org_id()
                pending = bool(await self._q(lambda tx, org=org: tx.fetchval("""/* pipeshub:graph.code_path_scope_pending */ SELECT
                    EXISTS (SELECT 1 FROM graph.nodes f JOIN graph.nodes x ON x.org_id = f.org_id AND x.coll = 'records' AND x.id = f.id
                        WHERE f.org_id = $1 AND f.coll = 'codeFiles' AND NOT (f.doc ? 'connectorId') AND x.doc->>'connectorId' IS NOT NULL)
                    OR EXISTS (SELECT 1 FROM graph.nodes WHERE org_id = $1 AND coll = 'recordGroups' AND NOT (doc ? 'repoKey') AND doc->>'groupName' IS NOT NULL)""", org), None))
            if pending:
                break
        self._raise_failed(errors)
        return pending

    # ---- records: revision-guarded write -------------------------------------------------------------------------
    async def compare_and_set_record_fields(
        self, record_ids: list[str], content_rev: str, fields: dict[str, Any], *, if_searchable: dict[str, Any] | None = None
    ) -> list[str]:
        org = current_org_id()
        keys = sorted({r for r in record_ids if r})
        if not keys:
            return []
        if "indexingStatus" in fields:
            fields = {**indexed_copy_fields(fields["indexingStatus"]), **fields}
        self._validator.validate_node_update("records", fields)
        if_searchable = if_searchable or {}
        if if_searchable:
            self._validator.validate_node_update("records", if_searchable)
        # The run rule reads the stored document in this statement; with no status in the fields the status is null and the patch is empty.
        run = sql_patch("n.doc", WriteKind.STATUS_VAR, now="$6::bigint", status="$5::text")
        # Locks are taken in id order, and the revision is read after the lock.
        rows = await self._q(lambda tx: tx.fetch(with_run_patch("""/* pipeshub:graph.compare_and_set_record_fields */ WITH l AS (SELECT id FROM graph.nodes
            WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[]) AND doc->>'contentRev' = $3 ORDER BY id FOR UPDATE)
            UPDATE graph.nodes n SET doc = (SELECT coalesce(jsonb_object_agg(_nv.key, _nv.value), '{}'::jsonb) FROM jsonb_each(n.doc || {RUN_PATCH} || $4::jsonb
                || CASE WHEN n.doc->>'indexingStatus' = $8 THEN $7::jsonb ELSE '{}'::jsonb END) AS _nv WHERE _nv.value <> 'null'::jsonb) FROM l WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = l.id RETURNING n.id""", run),
                                                  org, keys, content_rev, _j(fields), fields.get("indexingStatus"), get_epoch_timestamp_in_ms(),
                                                  _j(if_searchable), ProgressStatus.COMPLETED.value), None, write=True)
        return [r["id"] for r in rows]

    # ---- stage states --------------------------------------------------------------------------------------------
    async def stage_state_get(self, key: str) -> dict[str, Any] | None:
        org = current_org_id()
        r = await self._q(lambda tx: tx.fetchrow("/* pipeshub:graph.stage_state_get */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = $3",
                                                 org, _STAGES, key), None)
        return _doc(r["doc"]) if r else None

    async def stage_states_for_revision(self, virtual_record_id: str, rev: str) -> list[dict[str, Any]]:
        org = current_org_id()
        rows = None
        if 0 < len(virtual_record_id) <= 200 and 0 < len(rev) <= 200:      # the vetted read of graph_0007
            rows = await self._q(lambda tx: tx.fetch("/* pipeshub:graph.stage_states_by_revision */ SELECT doc FROM graph.stage_states_by_revision($1, $2)", virtual_record_id, rev), None)
            if len(rows) >= VETTED_BOUND:      # at its bound the answer may be partial
                rows = None
        if rows is None:
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.stage_states_for_revision */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = $2
                AND doc->>'virtualRecordId' = $3 AND doc->>'rev' = $4""", org, _STAGES, virtual_record_id, rev), None)
        return [_doc(r["doc"]) for r in rows]

    async def stage_state_create(self, document: dict[str, Any]) -> bool:
        org = current_org_id()
        self._validator.validate_node(_STAGES, document)
        return bool(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.stage_state_create */ WITH i AS (INSERT INTO graph.nodes (org_id, coll, id, doc)
            VALUES ($1, $2, $3, (SELECT coalesce(jsonb_object_agg(_nv.key, _nv.value), '{}'::jsonb) FROM jsonb_each($4::jsonb) AS _nv WHERE _nv.value <> 'null'::jsonb)) ON CONFLICT (org_id, coll, id) DO NOTHING RETURNING 1) SELECT count(*) FROM i""",
                                                  org, _STAGES, document["id"], _j(document)), None, write=True))

    async def stage_state_compare_and_set(self, key: str, expected: str, new: str, fields: dict[str, Any], *, expected_attempt: int | None = None) -> bool:
        org = current_org_id()
        self._validator.validate_node_update(_STAGES, {**fields, "status": new})
        return bool(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.stage_state_compare_and_set */ WITH u AS (UPDATE graph.nodes n
            SET doc = (SELECT coalesce(jsonb_object_agg(_nv.key, _nv.value), '{}'::jsonb) FROM jsonb_each(n.doc || $5::jsonb || jsonb_build_object('status', $4::text)) AS _nv WHERE _nv.value <> 'null'::jsonb)
            WHERE n.org_id = $1 AND n.coll = $2 AND n.id = $3 AND n.doc->>'status' = $6 AND ($7::bigint IS NULL OR (n.doc->>'attempt')::bigint = $7)
            RETURNING 1) SELECT count(*) FROM u""", org, _STAGES, key, new, _j(fields), expected, expected_attempt), None, write=True))

    async def stage_state_followers_cas(self, key: str, *, expected_attempt: int, expected_after_key: str | None, after_key: str | None, clear_due: bool) -> bool:
        """Follower progress on a stage state, in one statement fenced on the run's ``attempt`` and on the ``followersAfterKey`` the caller read
        (absent reads as None); not on ``updatedAtMs``, which every page of a chain moves. A page moves ``updatedAtMs`` too, so the coordinator
        sweep sees a live chain as recent. ``clear_due`` removes ``followersDue`` and ``followersAfterKey``."""
        org = current_org_id()
        patch = {} if clear_due or after_key is None else {"followersAfterKey": after_key}
        self._validator.validate_node_update(_STAGES, patch)
        return bool(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.stage_state_followers_cas */ WITH u AS (UPDATE graph.nodes n
            SET doc = CASE WHEN $6::boolean THEN n.doc - 'followersDue' - 'followersAfterKey'
                           ELSE n.doc || $5::jsonb || jsonb_build_object('updatedAtMs', (extract(epoch FROM clock_timestamp()) * 1000)::bigint) END
            WHERE n.org_id = $1 AND n.coll = $2 AND n.id = $3 AND (n.doc->>'attempt')::bigint = $4
              AND n.doc->>'followersAfterKey' IS NOT DISTINCT FROM $7::text
            RETURNING 1) SELECT count(*) FROM u""", org, _STAGES, key, expected_attempt, _j(patch), clear_due, expected_after_key), None, write=True))

    async def stage_states_followers_due(self, updated_before_ms: int, limit: int) -> list[dict[str, Any]]:
        current_or_system()
        out: list[dict[str, Any]] = []
        errors: list[tuple[str, Exception]] = []
        for org_id in await self._sweep_orgs():
            with self._sweep(org_id, errors):
                org = current_org_id()
                rows = await self._q(lambda tx, org=org: tx.fetch("""/* pipeshub:graph.stage_states_followers_due */ SELECT doc FROM graph.nodes
                    WHERE org_id = $1 AND coll = 'stageStates' AND doc->>'followersDue' = 'true' AND (doc->>'updatedAtMs')::bigint < $2
                    ORDER BY (doc->>'updatedAtMs')::bigint, id LIMIT $3""", org, updated_before_ms, limit), None)
                out += [{**_doc(r["doc"]), "orgId": org} for r in rows]
        self._raise_failed(errors)
        return sorted(out, key=lambda d: d.get("updatedAtMs") or 0)[:limit]

    async def get_stage_states_with_records(self, org_id: str, connector_id: str, stage: str, status: str, *, limit: int, after_key: str | None = None,
                                            exclude_indexing_statuses: list[str] | None = None) -> list[tuple[str, list[str]]]:
        """A page of the connector's ``stage`` states in ``status`` (by key after ``after_key``), each with the live, non-placeholder records of the
        connector on that state's revision whose ``indexingStatus`` is not excluded; a state none of whose records qualifies has an empty list."""
        org = current_org_id()
        if limit <= 0 or (org_id and org_id != org):
            return []
        rows = None
        if limit <= 1000 and all(isinstance(v, str) and 0 < len(v) <= 200 for v in (connector_id, stage, status)) and len(after_key or "") <= 200 and after_key != "":      # the vetted reads of graph_0008
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_stage_states_with_records_vetted */ WITH st AS (SELECT p.node_id AS id, p.doc->>'virtualRecordId' AS vrid, p.doc->>'rev' AS rev
                    FROM graph.stage_states_page($1, $2, $3, coalesce($4, ''), $5) p),
                  rr AS (SELECT x.node_id AS id, x.doc FROM graph.records_by_revision(
                    coalesce((SELECT array_agg(st.vrid ORDER BY st.id) FROM st WHERE length(st.vrid) BETWEEN 1 AND 200 AND length(st.rev) BETWEEN 1 AND 200), '{}'::text[]),
                    coalesce((SELECT array_agg(st.rev ORDER BY st.id) FROM st WHERE length(st.vrid) BETWEEN 1 AND 200 AND length(st.rev) BETWEEN 1 AND 200), '{}'::text[])) x)
                SELECT st.id AS key, coalesce(array_agg(r.id ORDER BY r.id) FILTER (WHERE r.id IS NOT NULL), '{}') AS records,
                  (SELECT count(*) FROM st x WHERE x.vrid IS NOT NULL AND x.rev IS NOT NULL AND NOT (length(x.vrid) BETWEEN 1 AND 200 AND length(x.rev) BETWEEN 1 AND 200)) AS skipped,
                  (SELECT count(*) FROM rr) AS read FROM st
                LEFT JOIN rr r ON r.doc->>'virtualRecordId' = st.vrid AND r.doc->>'contentRev' = st.rev
                  AND r.doc->>'connectorId' = $1 AND NOT coalesce((r.doc->>'isPlaceholder')::boolean, false) AND NOT coalesce((r.doc->>'isDeleted')::boolean, false)
                  AND NOT (coalesce(r.doc->>'indexingStatus', '') = ANY($6::text[]))
                GROUP BY st.id ORDER BY st.id""", connector_id, stage, status, after_key, limit, exclude_indexing_statuses or []), None)
            # The records read are at the bound of the function (they may be partial), or a state names a virtual record or revision the function does not
            # take: the plain statement reads the page.
            if rows and (rows[0]["read"] >= VETTED_BOUND or rows[0]["skipped"]):
                rows = None
        if rows is None:
            rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_stage_states_with_records */ WITH st AS (SELECT s.id, s.doc->>'virtualRecordId' AS vrid, s.doc->>'rev' AS rev
                    FROM graph.nodes s WHERE s.org_id = $1 AND s.coll = $2 AND s.doc->>'connectorId' = $3 AND s.doc->>'stage' = $4 AND s.doc->>'status' = $5
                      AND ($6::text IS NULL OR s.id > $6) ORDER BY s.id LIMIT $7)
                SELECT st.id AS key, coalesce(array_agg(r.id ORDER BY r.id) FILTER (WHERE r.id IS NOT NULL), '{}') AS records FROM st
                LEFT JOIN graph.nodes r ON r.org_id = $1 AND r.coll = 'records' AND r.doc->>'virtualRecordId' = st.vrid AND r.doc->>'contentRev' = st.rev
                  AND r.doc->>'connectorId' = $3 AND NOT coalesce((r.doc->>'isPlaceholder')::boolean, false) AND NOT coalesce((r.doc->>'isDeleted')::boolean, false)
                  AND NOT (coalesce(r.doc->>'indexingStatus', '') = ANY($8::text[]))
                GROUP BY st.id ORDER BY st.id""", org, _STAGES, connector_id, stage, status, after_key, limit, exclude_indexing_statuses or []), None)
        return [(r["key"], list(r["records"])) for r in rows]

    async def get_record_content_revs(self, record_ids: list[str], *, status_field: str, statuses: list[str],
                                      exclude_indexing_statuses: list[str] | None = None) -> dict[str, str | None]:
        """Record id -> ``contentRev`` (None when it has none), for the given live records whose ``status_field`` is still in ``statuses`` and whose
        ``indexingStatus`` is not excluded: a revision returned is one the record holds while still selected."""
        org = current_org_id()
        keys = [r for r in dict.fromkeys(record_ids) if r]
        if not keys or not statuses:
            return {}
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.get_record_content_revs */ SELECT r.id, nullif(r.doc->>'contentRev', '') AS rev FROM graph.nodes r
            WHERE r.org_id = $1 AND r.coll = 'records' AND r.id = ANY($2::text[]) AND r.doc->>$3::text = ANY($4::text[])
              AND NOT (coalesce(r.doc->>'indexingStatus', '') = ANY($5::text[])) AND NOT coalesce((r.doc->>'isDeleted')::boolean, false)""",
                                                  org, keys, status_field, statuses, exclude_indexing_statuses or []), None)
        return {r["id"]: r["rev"] for r in rows}

    async def stage_states_stale(self, statuses: list[str], updated_before_ms: int, limit: int) -> list[dict[str, Any]]:
        current_or_system()
        out: list[dict[str, Any]] = []
        errors: list[tuple[str, Exception]] = []
        for org_id in await self._sweep_orgs():
            with self._sweep(org_id, errors):
                org = current_org_id()
                wanted = sorted(set(statuses))      # the function bounds the array's items, not its distinct values
                if len(wanted) <= 20 and all(0 < len(x) <= 100 for x in wanted) and 1 <= limit <= 1000:      # the vetted read of graph_0010 (bounds of its arguments)
                    rows = await self._q(lambda tx, wanted=wanted: tx.fetch("/* pipeshub:graph.stage_states_stale_vetted */ SELECT doc FROM graph.stage_states_stale($1::text[], $2::bigint, $3)",
                                                              wanted, updated_before_ms, limit), None)
                else:
                    rows = await self._q(lambda tx, org=org: tx.fetch("""/* pipeshub:graph.stage_states_stale */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = $2
                        AND doc->>'status' = ANY($3::text[]) AND doc->'updatedAtMs' < to_jsonb($4::bigint) ORDER BY doc->'updatedAtMs' LIMIT $5""",
                                                              org, _STAGES, statuses, updated_before_ms, limit), None)
                out += [{**_doc(r["doc"]), "orgId": org} for r in rows]    # the row's org, not the document's own claim
        self._raise_failed(errors)
        return sorted(out, key=lambda d: d.get("updatedAtMs") or 0)[:limit]

    async def stage_states_delete_for_virtual_records(self, virtual_record_ids: list[str]) -> int:
        org = current_org_id()
        ids = sorted({v for v in virtual_record_ids if v})
        if not ids:
            return 0
        return int(await self._q(lambda tx: tx.fetchval("""/* pipeshub:graph.stage_states_delete_for_virtual_records */ WITH d AS (DELETE FROM graph.nodes
            WHERE org_id = $1 AND coll = $2 AND doc->>'virtualRecordId' = ANY($3::text[]) AND doc ? 'rev' RETURNING 1) SELECT count(*) FROM d""",
                                                  org, _STAGES, ids), None, write=True) or 0)

    # ---- stored-write protocol: pointers and unheld revisions -------------------------------------------------------
    async def _pointer_page(self, after_key: str | None, limit: int) -> list[dict]:
        org = current_org_id()
        if limit <= 0:
            return []
        rows = await self._q(lambda tx: tx.fetch("""/* pipeshub:graph.pointer_page */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = $2
            AND ($3::text IS NULL OR id > $3) ORDER BY id LIMIT $4""", org, _POINTERS, after_key, limit), None)
        return [_doc(r["doc"]) for r in rows]

    async def get_switch_pointers(self, after_key: str | None, limit: int) -> list[dict[str, Any]]:
        current_or_system()
        out = []
        errors: list[tuple[str, Exception]] = []
        for org_id in await self._sweep_orgs():
            with self._sweep(org_id, errors):
                org = current_org_id()
                out += [{"virtualRecordId": d["id"], "orgId": org, "documentId": d.get("documentId"), "switchSeq": d.get("switchSeq"),
                         "lastSwitchAt": d.get("lastSwitchAt"), "retired": _retired(d.get("retired"))} for d in await self._pointer_page(after_key, limit)]
        self._raise_failed(errors)
        return _page_whole_ids(out, limit)

    async def get_revision_pointers(self, after_key: str | None, limit: int) -> list[dict[str, Any]]:
        current_or_system()
        out = []
        errors: list[tuple[str, Exception]] = []
        for org_id in await self._sweep_orgs():
            with self._sweep(org_id, errors):
                org = current_org_id()
                out += [{"virtualRecordId": d["id"], "orgId": org, "currentRev": d.get("currentRev"), "previousRev": d.get("previousRev")}
                        for d in await self._pointer_page(after_key, limit)]
        self._raise_failed(errors)
        return _page_whole_ids(out, limit)

    async def stage_states_unheld_revisions(self, virtual_record_ids: list[str], *, updated_before_ms: int) -> list[tuple[str, str]]:
        """``(virtualRecordId, rev)`` with stage states, held by no record (``contentRev``, trash included), newest state older than the cut-off."""
        current_or_system()
        ids = sorted({v for v in virtual_record_ids if v})
        if not ids:
            return []
        out: list[tuple[str, str]] = []
        errors: list[tuple[str, Exception]] = []
        for org_id in await self._sweep_orgs():
            with self._sweep(org_id, errors):
                org = current_org_id()
                out += await _unheld_revisions(self._q, org, ids, updated_before_ms)
        self._raise_failed(errors)
        return sorted(out)

    async def stage_states_delete_unheld_revisions(self, revisions: list[tuple[str, str]], *, updated_before_ms: int) -> int:
        """Delete the stage states of each pair that still meets the rule above, decided again inside the delete.

        The states are locked first and the rule is read by a second statement: under READ COMMITTED the DELETE alone re-checks only the row it
        locks, not the age or the holder its own subquery computed, so a state claimed (updated) while this waited would be deleted."""
        current_or_system()
        pairs = sorted({(v, r) for v, r in revisions if v and r})
        if not pairs:
            return 0
        deleted = 0
        errors: list[tuple[str, Exception]] = []
        for org_id in await self._sweep_orgs():
            with self._sweep(org_id, errors):
                org = current_org_id()

                async def run(tx: Any, org: str = org) -> int:  # noqa: ANN401
                    vs, rs = [v for v, _ in pairs], [r for _, r in pairs]
                    await tx.fetch("""/* pipeshub:graph.stage_states_lock_revisions */ SELECT s.id FROM graph.nodes s JOIN unnest($3::text[], $4::text[]) p(v, rev)
                        ON s.doc->>'virtualRecordId' = p.v AND s.doc->>'rev' = p.rev WHERE s.org_id = $1 AND s.coll = $2 ORDER BY s.id FOR UPDATE OF s""",
                                   org, _STAGES, vs, rs)
                    return await tx.fetchval("""/* pipeshub:graph.stage_states_delete_unheld_revisions */ WITH g AS (SELECT p.v, p.rev,
                            (SELECT max(coalesce((s.doc->>'updatedAtMs')::numeric, 0)) FROM graph.nodes s WHERE s.org_id = $1 AND s.coll = $2
                               AND s.doc->>'virtualRecordId' = p.v AND s.doc->>'rev' = p.rev) AS newest
                          FROM unnest($3::text[], $4::text[]) AS p(v, rev)),
                        ok AS (SELECT g.v, g.rev FROM g WHERE g.newest < $5::bigint AND NOT EXISTS (SELECT 1 FROM graph.nodes r WHERE r.org_id = $1 AND r.coll = 'records' AND r.doc->>'virtualRecordId' = g.v AND (r.doc->>'contentRev' = g.rev OR (r.doc->>'hasIndexedCopy' = 'true' AND r.doc->>'indexingStatus' IS NOT NULL AND r.doc->>'indexingStatus' <> 'COMPLETED' AND coalesce(r.doc->>'isPlaceholder', 'false') <> 'true')))),
                        d AS (DELETE FROM graph.nodes s USING ok WHERE s.org_id = $1 AND s.coll = $2 AND s.doc->>'virtualRecordId' = ok.v AND s.doc->>'rev' = ok.rev RETURNING 1)
                        SELECT count(*) FROM d""", org, _STAGES, vs, rs, updated_before_ms)
                deleted += int(await self._q(run, None, write=True) or 0)
        self._raise_failed(errors)
        return deleted
